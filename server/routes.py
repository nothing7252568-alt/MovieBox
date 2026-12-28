import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Path, Request, Response
from fastapi.responses import StreamingResponse

from config import settings
from logger import logger
from server.manifest import Manifest, get_manifest
from streaming.metadata import resolve_imdb_id
from streaming.provider import (
    extract_streams,
    find_all_matches,
)
from streaming.cards import build_cards, highest_quality_per_language

router = APIRouter()

# Short in-memory cache for stream listings (resolved cards).
_STREAM_CACHE: dict[tuple, tuple[float, dict]] = {}
_STREAM_CACHE_TTL = 600.0
_STREAM_CACHE_MAX = 400

STREAM_PROXY_UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
)
STREAM_PROXY_REFERER = "https://moviebox01.com/"
# Used when STREAM_PROXY_SECRET is not set. Tokens stay valid only for this process.
_EPHEMERAL_PROXY_SECRET = secrets.token_urlsafe(32)


def _proxy_secret() -> bytes:
    secret = str(getattr(settings, "STREAM_PROXY_SECRET", "") or "").strip()
    return (secret or _EPHEMERAL_PROXY_SECRET).encode("utf-8")


def _sign_proxy_payload(payload: str) -> str:
    return hmac.new(_proxy_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _encode_proxy_token(url: str) -> str:
    ttl = max(1, int(getattr(settings, "STREAM_PROXY_TTL", 3600) or 3600))
    expires = int(time.time()) + ttl
    payload = f"{expires}|{url}"
    encoded = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{encoded}.{_sign_proxy_payload(payload)}"


def _decode_proxy_token(token: str) -> str | None:
    if not token or len(token) > 4096 or "." not in token:
        return None
    encoded, signature = token.rsplit(".", 1)
    padding = "=" * ((4 - len(encoded) % 4) % 4)
    try:
        payload = base64.urlsafe_b64decode(encoded + padding).decode("utf-8")
    except Exception:
        return None
    if not hmac.compare_digest(signature, _sign_proxy_payload(payload)):
        return None
    expires_raw, sep, url = payload.partition("|")
    if not sep or not url.isprintable():
        return None
    try:
        expires = int(expires_raw)
    except ValueError:
        return None
    if expires < int(time.time()):
        return None
    return url


def _allowed_proxy_hosts() -> list[str]:
    raw = getattr(settings, "STREAM_PROXY_HOSTS", "hakunaymatata.com,aoneroom.com")
    return [h.strip().lower().lstrip(".") for h in str(raw).split(",") if h.strip()]


def _is_allowed_stream_url(url: str) -> bool:
    try:
        parsed = urlsplit(str(url))
    except Exception:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    # Never proxy the short decoy clip host/path.
    if host == "macdn.aoneroom.com" or "/other/" in parsed.path.lower():
        return False
    for allowed in _allowed_proxy_hosts():
        if host == allowed or host.endswith("." + allowed):
            return True
    return False


def _public_base_url(request: Request) -> str:
    for candidate in (getattr(settings, "PUBLIC_BASE_URL", ""), settings.KEEP_ALIVE_URL):
        if candidate:
            parsed = urlsplit(candidate.strip())
            if parsed.scheme in ("http", "https") and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")

    base = str(request.base_url).rstrip("/")
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    if proto in ("http", "https") and host:
        return f"{proto}://{host}".rstrip("/")
    if proto in ("http", "https"):
        return re.sub(r"^https?://", proto + "://", base)
    if request.url.hostname not in ("localhost", "127.0.0.1", "::1"):
        base = re.sub(r"^http://", "https://", base)
    return base


def _proxy_stream_url(request: Request, source_url: str) -> str:
    return f"{_public_base_url(request)}/proxy/{_encode_proxy_token(source_url)}"


def parse_config(config_str: str) -> dict:
    try:
        padding = 4 - (len(config_str) % 4)
        if padding != 4:
            config_str += "=" * padding
        decoded = base64.urlsafe_b64decode(config_str).decode("utf-8")
        return json.loads(decoded)
    except Exception:
        return {}

@router.get("/{config}/manifest.json")
async def manifest_endpoint(request: Request, config: str) -> Manifest:
    manifest = get_manifest()
    manifest.logo = _public_base_url(request) + "/logo.png"
    return manifest

@router.get("/manifest.json")
async def manifest_endpoint_no_config(request: Request) -> Manifest:
    manifest = get_manifest()
    manifest.logo = _public_base_url(request) + "/logo.png"
    return manifest

def _no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"

@router.get("/{config}/stream/{type}/{id}.json")
async def stream_endpoint_with_config(
    request: Request,
    response: Response,
    config: str,
    type: Annotated[str, Path(...)],
    id: Annotated[str, Path(...)],
):
    _no_cache(response)
    return await handle_stream(type, id, config, request)

@router.get("/stream/{type}/{id}.json")
async def stream_endpoint(
    request: Request,
    response: Response,
    type: Annotated[str, Path(...)],
    id: Annotated[str, Path(...)],
):
    _no_cache(response)
    return await handle_stream(type, id, "", request)


@router.api_route("/proxy/{token}", methods=["GET", "HEAD"])
async def stream_proxy(request: Request, token: str):
    """Stream the CDN file with the headers the CDN expects and forward Range requests."""
    source_url = _decode_proxy_token(token)
    if not source_url or not _is_allowed_stream_url(source_url):
        raise HTTPException(status_code=400, detail="Invalid or expired stream URL")

    headers = {
        "User-Agent": STREAM_PROXY_UA,
        "Referer": STREAM_PROXY_REFERER,
        "Origin": STREAM_PROXY_REFERER.rstrip("/"),
        "Accept": "*/*",
        "Accept-Language": "en",
    }
    for header in ("range", "if-range"):
        value = request.headers.get(header)
        if value:
            headers[header.title()] = value
    logger.info(f"Proxy {request.method} range_in={request.headers.get('range')} forwarded={headers.get('Range')} src={source_url[:60]}")

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10, read=60, write=30, pool=10),
        follow_redirects=True,
    )
    upstream_request = client.build_request(request.method, source_url, headers=headers)
    try:
        upstream = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        logger.warning(f"Stream proxy fetch failed: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=502, detail="Could not reach stream CDN")

    if upstream.status_code >= 400:
        status = upstream.status_code
        await upstream.aclose()
        await client.aclose()
        logger.warning(f"Stream CDN rejected proxy request with HTTP {status}")
        raise HTTPException(status_code=502, detail=f"Stream CDN returned HTTP {status}")

    response_headers = {
        "Accept-Ranges": upstream.headers.get("accept-ranges", "bytes"),
        "Cache-Control": "no-store",
    }
    for header in ("content-range", "content-length"):
        value = upstream.headers.get(header)
        if value:
            response_headers[header.title()] = value

    media_type = upstream.headers.get("content-type", "video/mp4")
    if request.method == "HEAD":
        await upstream.aclose()
        await client.aclose()
        return Response(status_code=upstream.status_code, headers=response_headers, media_type=media_type)

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                if chunk:
                    yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        media_type=media_type,
        headers=response_headers,
    )

async def handle_stream(type: str, id: str, config_str: str, request: Request | None = None):
    logger.info(f"Received stream request: type={type}, id={id}")
    if type not in ["movie", "series"]:
        raise HTTPException(status_code=404, detail="Unsupported type")

    cache_key = (type, id, config_str or "")
    cached = _STREAM_CACHE.get(cache_key)
    if cached is not None and (time.time() - cached[0]) < _STREAM_CACHE_TTL:
        return cached[1]

    config = parse_config(config_str)
    min_res = config.get("resolution", "all")
    layout = config.get("layout", "cinematic")

    parts = id.split(":")
    imdb_id = parts[0]
    season = 1
    episode = 1

    if type == "series" and len(parts) >= 3:
        season = int(parts[1])
        episode = int(parts[2])

    meta = await resolve_imdb_id(type, imdb_id)
    title = meta.get("name")
    
    logger.info(f"Cinemeta resolved ID {imdb_id} to title: '{title}'")

    if not title:
        logger.warning(f"Failed to resolve title for {imdb_id}")
        return {"streams": []}

    year_match = re.search(r"\d{4}", str(meta.get("releaseInfo", ""))) or re.search(r"\d{4}", str(meta.get("year", "")))
    year = year_match.group(0) if year_match else ""

    matches = await find_all_matches(title, year, is_movie=(type == "movie"), season=season)
    if not matches:
        return {"streams": []}

    stream_results = await extract_streams(matches, type == "movie", season, episode)

    logger.info(f"Total streams extracted before filtering: {len(stream_results)}")

    # Build MovieBox-style cards: one per audio language / quality / URL.
    is_movie = (type == "movie")
    cards = build_cards(
        title=title,
        streams=stream_results,
        is_movie=is_movie,
        season=season,
        episode=episode,
    )

    # Show only the highest quality card for each language.
    cards = highest_quality_per_language(cards)

    # Apply minimum resolution filter from config.
    def _quality_rank(q):
        return {"1080p": 4, "720p": 3, "480p": 2, "360p": 1}.get(q, 0)

    min_rank = 0
    if min_res == "4k":
        min_rank = 5
    elif min_res == "1080p":
        min_rank = 4
    elif min_res == "720p":
        min_rank = 3

    filtered = []
    for card in cards:
        q = None
        desc = card.get("description", "")
        m = None
        import re as _re
        mm = _re.search(r"Quality:\s*(\S+)", desc)
        if mm:
            q = mm.group(1)
        if min_rank and _quality_rank(q or "") < min_rank:
            continue
        if layout == "torrentio":
            card["description"] = card["description"].replace(" | ", "\n")
        filtered.append(card)

    # Ensure no internal sorting fields remain.
    for card in filtered:
        for k in [k for k in list(card.keys()) if k.startswith("_")]:
            card.pop(k, None)
        bh = card.get("behaviorHints")
        if isinstance(bh, dict):
            for k in [k for k in list(bh.keys()) if k.startswith("_")]:
                bh.pop(k, None)

        # Play streams through this addon. The CDN rejects requests without the
        # MovieBox Referer/UA, and Stremio cannot send those on its own for Web.
        source_url = card.get("url")
        if (
            request is not None
            and getattr(settings, "STREAM_PROXY", True)
            and isinstance(source_url, str)
            and _is_allowed_stream_url(source_url)
        ):
            card["url"] = _proxy_stream_url(request, source_url)
            if isinstance(bh, dict):
                # Proxied HTTPS MP4 is web-ready, so the Web player can play it too.
                bh["notWebReady"] = False

    result = {"streams": filtered}
    if filtered:
        if len(_STREAM_CACHE) >= _STREAM_CACHE_MAX:
            _STREAM_CACHE.clear()
        _STREAM_CACHE[cache_key] = (time.time(), result)
    return result
