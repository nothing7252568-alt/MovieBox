import asyncio
import json
import re
import time
import uuid

from config import settings
from logger import logger
from moviebox.client import MovieBoxClient
from typing import Any

from moviebox.models import (
    DownloadableFilesModel,
    PagerModel,
    SearchResultsModel,
    SubjectModel,
    VideoFileModel,
)


class MovieBoxParser:
    def __init__(self, client: MovieBoxClient):
        self.client = client
        self._website_cache: dict[tuple[str, int, int], tuple[float, dict]] = {}
        self._website_locks: dict[tuple[str, int, int], asyncio.Lock] = {}

    WEBSITE_CACHE_TTL = 120
    WEBSITE_BASE = "https://h5-api.aoneroom.com"
    WEBSITE_SITE = "https://moviebox01.com"
    _BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    _VISITOR_ID = str(uuid.uuid4())

    @classmethod
    def _detail_path(cls, subject_id: str) -> str:
        try:
            rest = int(str(subject_id))
        except (TypeError, ValueError):
            return ""
        out = []
        while rest > 0:
            out.append(cls._BASE62[rest % 62])
            rest //= 62
        return "".join(out)

    async def get_website_play(self, subject_id: str, season: int, episode: int, is_movie: bool) -> dict:
        se = 0 if is_movie else int(season or 0)
        ep = 0 if is_movie else int(episode or 0)
        key = (str(subject_id), se, ep)
        cached = self._website_cache.get(key)
        if cached is not None and (time.time() - cached[0]) < self.WEBSITE_CACHE_TTL:
            return cached[1]
        lock = self._website_locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._website_cache.get(key)
            if cached is not None and (time.time() - cached[0]) < self.WEBSITE_CACHE_TTL:
                return cached[1]
            return await self._get_website_play_impl(subject_id, season, episode, is_movie)

    async def _get_website_play_impl(self, subject_id: str, season: int, episode: int, is_movie: bool) -> dict:
        se = 0 if is_movie else int(season or 0)
        ep = 0 if is_movie else int(episode or 0)
        key = (str(subject_id), se, ep)
        cached = self._website_cache.get(key)
        if cached is not None and (time.time() - cached[0]) < self.WEBSITE_CACHE_TTL:
            return cached[1]

        detail_path = self._detail_path(subject_id)
        if not detail_path:
            return {}
        page_url = f"{self.WEBSITE_SITE}/detail/{detail_path}"
        base_url = (
            f"{self.WEBSITE_BASE}/wefeed-h5api-bff/subject/play"
            f"?subjectId={subject_id}&se={se}&ep={ep}&detailPath={detail_path}&streamSignType=1"
        )
        headers = {
            "Accept": "application/json",
            "Referer": page_url,
            "Origin": self.WEBSITE_SITE,
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
            ),
            "Accept-Language": "en",
            "sec-ch-ua": '"Chromium";v="159", "Not/A)Brand";v="8"',
            "sec-ch-ua-mobile": "?1",
            "sec-ch-ua-platform": '"Android"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "cross-site",
            "x-client-info": '{"timezone":"Asia/Kolkata"}',
            "x-no-high-risk-restrict": "0",
            "x-request-lang": "en",
            "x-vip-restrict": "0",
            "x-u-aid": self._VISITOR_ID,
            # Non-breaking space must be sent as a raw Latin-1 byte; httpx rejects non-ASCII str headers.
            "x-fetc-url": b"h5sec\xa0",
            "x-fetch-thief": b"everyday\xa0",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        best: dict = {}
        best_streams: dict[tuple, dict] = {}
        best_times: dict[tuple, int] = {}
        # Refresh links before their signed lifetime ends.
        fresh_window = max(60, settings.SIGNED_URL_TTL - settings.SIGNED_URL_REFRESH_BUFFER)
        for attempt in range(2):
            # Changing query values bypass the API cache and ask for new signed links.
            url = f"{base_url}&_={int(time.time() * 1000)}&try={attempt}"
            data: dict = {}
            try:
                response = await self.client.request_via_pool("GET", url, headers=headers)
                logger.info(f"PLAY attempt={attempt} status={response.status_code} code={response.json().get('code') if response.status_code==200 else None}")
                if response.status_code == 200:
                    body = response.json()
                    if isinstance(body, dict) and body.get("code", 1) == 0:
                        data = body.get("data") or {}
                        if not isinstance(data, dict):
                            data = {}
            except Exception:
                data = {}
            if data:
                best = dict(data)
                all_fresh = True
                now = time.time()
                for stream in data.get("streams") or []:
                    if not isinstance(stream, dict):
                        continue
                    t = self._sign_timestamp(stream.get("url") or "")
                    if t and (now - t) > fresh_window:
                        all_fresh = False
                    stream_key = (
                        str(stream.get("resolutions") or stream.get("resolution") or ""),
                        str(stream.get("codecName") or ""),
                    )
                    if stream_key not in best_streams or (t or 0) > best_times.get(stream_key, -1):
                        best_streams[stream_key] = stream
                        best_times[stream_key] = t or 0
                if not data.get("streams") or all_fresh:
                    break
            await asyncio.sleep(0.05)
        if best_streams:
            best["streams"] = list(best_streams.values())
        data = best
        if data:
            self._website_cache[key] = (time.time(), data)
            logger.debug("Website play data for %s se=%s ep=%s: %s streams", subject_id, se, ep, len(data.get("streams") or []))
        return data

    @staticmethod
    def _sign_timestamp(url: str) -> int:
        match = re.search(r"[?&]t=(\d+)", url or "")
        return int(match.group(1)) if match else 0

    def website_streams_to_files(self, data: dict, season: int, episode: int) -> list[VideoFileModel]:
        files: list[VideoFileModel] = []
        seen: set[tuple[int, str]] = set()
        for stream in (data or {}).get("streams") or []:
            if not isinstance(stream, dict):
                continue
            url = stream.get("url") or ""
            if not url:
                continue
            duration = stream.get("duration") or 0
            if not self._is_real_resource(url, duration):
                continue
            resolution = self._parse_resolution(stream.get("resolutions") or stream.get("resolution"))
            if resolution not in (360, 480, 720, 1080):
                continue
            try:
                size = int(stream.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            key = (resolution, url)
            if key in seen:
                continue
            seen.add(key)
            try:
                files.append(VideoFileModel(
                    resourceLink=url,
                    resolution=resolution,
                    size=size,
                    sourceUrl="",
                    se=season,
                    ep=episode,
                    duration=int(duration or 0),
                    codecName=str(stream.get("codecName") or ""),
                ))
            except Exception:
                continue
        return files

    # MovieBox subject types: 1 movie, 2 series, 7 episodic drama, 8 anime.
    MOVIE_SUBJECT_TYPES = {1, 8}
    SERIES_SUBJECT_TYPES = {2, 7, 8}

    async def _ensure_h5_token(self, force: bool = False) -> None:
        if not force and getattr(self.client, "h5_token", None):
            return
        try:
            headers = {
                "Accept": "application/json",
                "User-Agent": (
                    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
                ),
                "Referer": f"{self.WEBSITE_SITE}/",
                "Origin": self.WEBSITE_SITE,
            }
            response = await self.client.request_via_pool(
                "GET",
                f"{self.WEBSITE_BASE}/wefeed-h5api-bff/subject/trending?page=1&perPage=1",
                headers=headers,
            )
            self._absorb_h5_token(response)
        except Exception:
            pass

    def _absorb_h5_token(self, response) -> None:
        try:
            x_user = response.headers.get("x-user")
            if x_user:
                import json as _json
                token = _json.loads(x_user).get("token")
                if token:
                    self.client.h5_token = token
        except Exception:
            pass

    async def search(self, query: str, is_movie: bool, page: int = 1, per_page: int = 10) -> SearchResultsModel:
        from moviebox.proxypool import get_pool

        # Mobile search is blocked on cloud hosts. When that is known, go
        # straight to H5 search: retrying mobile through proxies only wastes
        # the gateway timeout. Dub variants are restored via fallback subject
        # ids in streaming/provider.py.
        if get_pool().direct_blocked:
            last_exc = None
            for _ in range(3):
                try:
                    return await self.search_h5(query, is_movie, page, per_page)
                except Exception as exc:
                    last_exc = exc
                    await asyncio.sleep(0.2)
            raise last_exc
        try:
            return await self._search_mobile(query, is_movie, page, per_page)
        except Exception as exc:
            logger.warning(f"Mobile search blocked ({exc}); using H5 search")
            return await self.search_h5(query, is_movie, page, per_page)

    async def _search_mobile(self, query: str, is_movie: bool, page: int = 1, per_page: int = 10) -> SearchResultsModel:
        allowed_types = self.MOVIE_SUBJECT_TYPES if is_movie else self.SERIES_SUBJECT_TYPES
        # Ask for all types, then filter locally. This keeps anime and episodic titles.
        payload = {
            "keyword": query,
            "page": page,
            "perPage": per_page,
            "subjectType": 0,
            "tabId": "All"
        }

        try:
            data = await self.client.post("/wefeed-mobile-bff/subject-api/search/v2", payload)

            results = data.get("results", [])
            items = []
            if results:
                subjects = results[0].get("subjects", [])
                for sub in subjects:
                    if sub.get("subjectType") in allowed_types:
                        items.append(sub)

            data["items"] = items
            return SearchResultsModel.model_validate(data)
        except ValueError:
            # API-level failure on search/v2: retry the legacy search endpoint.
            payload.pop("tabId", None)
            data = await self.client.post("/wefeed-mobile-bff/subject-api/search", payload)

            items = []
            for sub in data.get("items", []):
                if sub.get("subjectType") in allowed_types:
                    items.append(sub)

            data["items"] = items
            return SearchResultsModel.model_validate(data)

    async def search_h5(self, query: str, is_movie: bool, page: int = 1, per_page: int = 10) -> SearchResultsModel:
        """Search through the H5 site API, which works from datacenter IPs via the proxy pool."""
        allowed_types = self.MOVIE_SUBJECT_TYPES if is_movie else self.SERIES_SUBJECT_TYPES
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Referer": self.WEBSITE_SITE + "/",
            "Origin": self.WEBSITE_SITE,
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
            ),
            "x-client-info": '{"timezone":"Asia/Kolkata"}',
            "x-request-lang": "en",
            "x-fetc-url": b"h5sec\xa0",
            "x-fetch-thief": b"everyday\xa0",
        }
        token = ""
        try:
            r0 = await self.client.request_via_pool(
                "POST",
                self.WEBSITE_BASE + "/wefeed-h5api-bff/subject/search-suggest",
                headers=headers,
                content=b'{"keyword":"a","perPage":1}',
            )
            token = json.loads(r0.headers.get("x-user", "{}")).get("token", "")
        except Exception:
            token = getattr(self.client, "h5_token", "") or ""
        h2 = dict(headers)
        if token:
            h2["Authorization"] = "Bearer " + token
        body = json.dumps(
            {"keyword": query, "page": page, "perPage": min(per_page, 8), "subjectType": 0}
        )
        r = await self.client.request_via_pool(
            "POST",
            self.WEBSITE_BASE + "/wefeed-h5api-bff/subject/search",
            headers=h2,
            content=body.encode(),
        )
        if r.status_code in (403, 406):
            # Retry with progressively shorter keywords and smaller page sizes:
            # the H5 search endpoint rejects long queries and large pages with 406.
            for short_words, pp in ((3, 5), (2, 3), (1, 3)):
                short = " ".join(query.split()[:short_words]) if len(query.split()) > short_words else query
                if not short.strip():
                    continue
                body = json.dumps(
                    {"keyword": short, "page": page, "perPage": pp, "subjectType": 0}
                )
                r = await self.client.request_via_pool(
                    "POST",
                    self.WEBSITE_BASE + "/wefeed-h5api-bff/subject/search",
                    headers=h2,
                    content=body.encode(),
                )
                if r.status_code < 400:
                    break
        if r.status_code >= 400:
            raise RuntimeError(f"H5 search status {r.status_code}")
        d = r.json()
        rows = (d.get("data") or {}).get("items") or []
        items = []
        for it in rows:
            if it.get("subjectType") not in allowed_types:
                continue
            title = it.get("title") or ""
            if not title or not it.get("subjectId"):
                continue
            items.append(
                {
                    "subjectId": str(it.get("subjectId")),
                    "title": title,
                    "releaseDate": it.get("releaseDate") or "1970-01-01",
                    "subjectType": it.get("subjectType") or 0,
                    "corner": it.get("corner") or "",
                    "dubs": it.get("dubs") or [],
                    "detailPath": it.get("detailPath") or "",
                }
            )
        return SearchResultsModel.model_validate(
            {
                "pager": {"page": page, "hasMore": len(rows) >= per_page, "nextPage": page + 1},
                "items": items,
            }
        )

    async def get_ugc_first(self, subject_id: str) -> dict:
        return await self.client.get(f"/wefeed-mobile-bff/ugc/video/first-by-subject?subjectId={subject_id}")

    @staticmethod
    def _parse_resolution(value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, bool):
            return 0
        if isinstance(value, (list, tuple)):
            if not value:
                return 0
            value = value[0]
        if isinstance(value, (int, float)):
            return int(value)
        s = str(value).strip().lower().replace("p", "")
        try:
            return int(s)
        except ValueError:
            return 0

    @staticmethod
    def _parse_episode_title(title: str) -> tuple[int, int]:
        m = re.search(r"s\s*(\d+)\s*ep?\s*(\d+)", str(title or "").lower())
        if m:
            return int(m.group(1)), int(m.group(2))
        m = re.search(r"season\s*(\d+).*episode\s*(\d+)", str(title or "").lower())
        if m:
            return int(m.group(1)), int(m.group(2))
        return 0, 0

    @staticmethod
    def _is_real_resource(url: str, duration: int) -> bool:
        s = str(url or "").lower()
        if "macdn.aoneroom.com" in s:
            return False
        if "aoneroom.com/other/" in s:
            return False
        try:
            d = int(duration or 0)
            if 1 <= d <= 119:
                return False
        except (TypeError, ValueError):
            pass
        return True

    def _resource_to_file(self, res: dict, se: int, ep: int) -> VideoFileModel | None:
        url = res.get("url") or res.get("resourceLink") or res.get("link")
        if not url:
            return None
        duration = res.get("duration") or res.get("durationSeconds") or 0
        if not self._is_real_resource(url, duration):
            return None
        resolution = self._parse_resolution(res.get("resolutions") or res.get("resolution") or res.get("res"))
        size = res.get("size") or res.get("sizeBytes") or res.get("size_bytes") or 0
        try:
            size = int(size)
        except (TypeError, ValueError):
            size = 0
        codec = res.get("codecName") or res.get("codec") or res.get("videoCodec") or ""
        try:
            vf = VideoFileModel(
                resourceLink=url,
                resolution=resolution,
                size=size,
                sourceUrl=res.get("sourceUrl") or res.get("source_url") or "",
                se=se,
                ep=ep,
                duration=int(duration or 0),
                codecName=str(codec or ""),
            )
            return vf
        except Exception:
            return None

    async def get_download_links(self, subject_id: str, resolution: int | str, is_movie: bool, season: int = 1, episode: int = 1, page: int = 1, per_page: int = 20) -> DownloadableFilesModel:
        target_res = self._parse_resolution(resolution)
        files: list[VideoFileModel] = []
        seen: set[tuple[int, str]] = set()

        # Primary source: the website play endpoint returns real full-length CDN URLs.
        try:
            website = await self.get_website_play(subject_id, season or 0, episode or 0, is_movie)
            if website:
                for vf in self.website_streams_to_files(website, season or 0, episode or 0):
                    if target_res not in (0, None) and int(vf.resolution) != int(target_res):
                        continue
                    key = (int(vf.resolution), str(vf.url))
                    if key in seen:
                        continue
                    seen.add(key)
                    files.append(vf)
                if files:
                    return DownloadableFilesModel(pager=PagerModel(has_more=False), file_list=files)
        except Exception:
            pass

        try:
            first = await self.get_ugc_first(subject_id)
        except Exception:
            first = {}

        ugc_video_id = first.get("ugcVideoId") or first.get("ugcVideoID")
        if not ugc_video_id and isinstance(first.get("ugcVideo"), dict):
            ugc_video_id = first.get("ugcVideo", {}).get("ugcVideoId")

        belong = first.get("belongToCollection") or first.get("belong_to_collection") or {}
        collection_id = belong.get("collectionId") or belong.get("collection_id")

        if is_movie:
            if ugc_video_id and str(ugc_video_id) not in ("", "0"):
                try:
                    data = await self.client.get(f"/wefeed-mobile-bff/ugc/video/download?ugcVideoId={ugc_video_id}")
                except Exception:
                    data = {}
                # Collect resources from various possible shapes.
                resource_items = []
                if isinstance(data, dict):
                    if isinstance(data.get("items"), list):
                        resource_items.extend(data.get("items", []))
                    if isinstance(data.get("resources"), list):
                        resource_items.append({"resources": data.get("resources", [])})
                    if isinstance(data.get("data"), dict):
                        dd = data.get("data")
                        if isinstance(dd.get("items"), list):
                            resource_items.extend(dd.get("items", []))
                        if isinstance(dd.get("resources"), list):
                            resource_items.append({"resources": dd.get("resources", [])})
                elif isinstance(data, list):
                    resource_items.extend(data)

                for item in resource_items:
                    res_list = item.get("resources") if isinstance(item, dict) else None
                    if not isinstance(res_list, list):
                        # item itself may be a resource
                        res_list = [item] if isinstance(item, dict) and ("url" in item or "resourceLink" in item) else []
                    for res in res_list:
                        if not isinstance(res, dict):
                            continue
                        vf = self._resource_to_file(res, season or 1, episode or 1)
                        if vf is None:
                            continue
                        if target_res not in (0, None) and int(vf.resolution) != int(target_res):
                            continue
                        key = (int(vf.resolution), str(vf.url))
                        if key in seen:
                            continue
                        seen.add(key)
                        files.append(vf)
        else:
            # Series: walk the collection download list to find the requested episode.
            if collection_id:
                page_num = 1
                found_resources: list[dict] = []
                max_pages = 10
                while page_num <= max_pages:
                    try:
                        data = await self.client.get(
                            f"/wefeed-mobile-bff/ugc/collection/download-list?collectionId={collection_id}&page={page_num}&perPage=30"
                        )
                    except Exception:
                        break
                    items = []
                    if isinstance(data, dict):
                        if isinstance(data.get("items"), list):
                            items = data.get("items", [])
                        elif isinstance(data.get("data"), dict) and isinstance(data.get("data", {}).get("items"), list):
                            items = data.get("data", {}).get("items", [])
                    if not items:
                        break
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        ep_title = item.get("epTitle") or item.get("ep_title") or item.get("title") or ""
                        s_num, e_num = self._parse_episode_title(ep_title)
                        if s_num and season and s_num != int(season):
                            continue
                        if e_num and episode and e_num != int(episode):
                            continue
                        # If no parsed numbers, accept only if this is the first page and nothing matched yet.
                        res_list = item.get("resources")
                        if not isinstance(res_list, list):
                            res_list = []
                        found_resources.extend(res_list)
                    pager = data.get("pager") if isinstance(data, dict) else None
                    if isinstance(data.get("data"), dict):
                        pager = data.get("data", {}).get("pager", pager)
                    has_more = False
                    if isinstance(pager, dict):
                        total = pager.get("totalCount") or pager.get("total") or 0
                        try:
                            if page_num * 30 < int(total):
                                has_more = True
                        except (TypeError, ValueError):
                            has_more = False
                    if not has_more:
                        # Also stop if we already found resources for the episode.
                        if found_resources:
                            break
                        # Otherwise try next page anyway up to limit.
                        if page_num >= max_pages:
                            break
                    page_num += 1
                    if found_resources:
                        break

                for res in found_resources:
                    if not isinstance(res, dict):
                        continue
                    vf = self._resource_to_file(res, season or 1, episode or 1)
                    if vf is None:
                        continue
                    if target_res not in (0, None) and int(vf.resolution) != int(target_res):
                        continue
                    key = (int(vf.resolution), str(vf.url))
                    if key in seen:
                        continue
                    seen.add(key)
                    files.append(vf)

        # Fallback: if nothing found, try the old resource endpoint for compatibility.
        if not files:
            try:
                path = f"/wefeed-mobile-bff/subject-api/resource?subjectId={subject_id}&resolution={resolution}&page={page}&perPage={per_page}"
                if not is_movie:
                    path += f"&se={season}&epFrom={episode}&epTo={episode}&all=0&pagerMode=0"
                data = await self.client.get(path)
                model = DownloadableFilesModel.model_validate(data)
                for vf in model.file_list:
                    # Drop obvious decoy.
                    if "macdn.aoneroom.com" in str(vf.url).lower():
                        continue
                    if target_res not in (0, None) and int(vf.resolution) != int(target_res):
                        continue
                    files.append(vf)
            except Exception:
                pass

        return DownloadableFilesModel(pager=PagerModel(has_more=False), file_list=files)
