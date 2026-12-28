import asyncio
import contextlib
import sys
from pathlib import Path

if __package__ in (None, ""):
    # Support: python server/app.py from any working directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse

from config import settings
from logger import logger
from moviebox.client import MovieBoxClient
from moviebox.parser import MovieBoxParser
from moviebox.proxypool import get_pool
from server.routes import router as main_router

from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = BASE_DIR / "assets"


def _health_target(url: str) -> str:
    url = url.rstrip("/")
    return url if url.endswith("/health") else f"{url}/health"


async def _refresh_token_once() -> bool:
    # Force a new login. start() may reuse the shared token and skip login.
    client = MovieBoxClient()
    client.client = httpx.AsyncClient(
        timeout=settings.REQUEST_TIMEOUT, follow_redirects=True
    )
    try:
        ok = await client._login()
        # Warm the H5 API too: search and streams use the H5 endpoint.
        try:
            await MovieBoxParser(client)._ensure_h5_token()
        except Exception as exc:
            logger.debug(f"H5 API warm-up failed: {exc}")
        return ok
    finally:
        await client.close()


async def _ping_once(target: str) -> int:
    # Self-ping must go directly to this server, not through an outbound proxy.
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        response = await client.get(target)
        return response.status_code


async def _token_keepalive_loop() -> None:
    """Keep the MovieBox API warm (guest token + H5 endpoint) so the first
    stream request already has a live session and returns cards."""
    while True:
        try:
            ok = await _refresh_token_once()
            if ok:
                logger.debug("API keep-alive refreshed")
        except Exception as exc:
            logger.debug(f"API keep-alive failed: {exc}")
        await asyncio.sleep(max(5, settings.KEEP_ALIVE_INTERVAL))


async def _server_keepalive_loop() -> None:
    """Optional self-ping to keep free hosting instances awake."""
    url = settings.KEEP_ALIVE_URL.strip()
    if not url:
        return
    target = _health_target(url)
    while True:
        try:
            await _ping_once(target)
        except Exception as exc:
            logger.debug(f"Server keep-alive ping failed: {exc}")
        await asyncio.sleep(max(5, settings.KEEP_ALIVE_INTERVAL))


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    # Start the free proxy pool (needed on cloud hosts whose IP is API-blocked).
    pool = get_pool()
    pool.start()
    # Warm the API once before serving so the very first stream request has a
    # live token and warm endpoints. Keep this short: the host health check
    # must pass quickly.
    try:
        await asyncio.wait_for(_refresh_token_once(), timeout=10)
    except Exception as exc:
        logger.debug(f"Initial API warm-up failed: {exc}")
    tasks = [
        asyncio.create_task(_token_keepalive_loop()),
        asyncio.create_task(_server_keepalive_loop()),
    ]
    logger.info(
        f"Keep-alive started (interval={settings.KEEP_ALIVE_INTERVAL}s, "
        f"self_ping={'on' if settings.KEEP_ALIVE_URL else 'off'})"
    )
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="MovieBox Stremio Addon", version=settings.VERSION, lifespan=lifespan)

if ASSETS_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(main_router)

@app.get("/", response_class=HTMLResponse)
async def root():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>MovieBox Stremio Addon</title>
        <link rel="icon" type="image/png" href="/assets/logo.png">
        <style>
            @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500&family=Outfit:wght@600;700&display=swap');
            body {
                font-family: 'Inter', sans-serif;
                background-color: #f4f4f5;
                color: #27272a;
                margin: 0;
                padding: 0;
                display: flex;
                justify-content: center;
                align-items: center;
                min-height: 100vh;
                -webkit-font-smoothing: antialiased;
            }
            .paper {
                background: white;
                padding: 3.5rem 3rem;
                border-radius: 16px;
                box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05), 0 24px 48px -12px rgba(0, 0, 0, 0.08);
                max-width: 440px;
                width: 100%;
                box-sizing: border-box;
                text-align: center;
            }
            h1 { 
                font-family: 'Outfit', sans-serif;
                font-weight: 700; 
                margin: 0 0 0.5rem 0; 
                font-size: 32px;
                color: #09090b;
                letter-spacing: -0.5px;
            }
            p { 
                font-weight: 400; 
                color: #71717a; 
                line-height: 1.6; 
                font-size: 15px; 
                margin-bottom: 2.5rem; 
            }
            .btn {
                display: inline-block;
                width: 100%;
                padding: 14px;
                background: linear-gradient(135deg, #8b5cf6 0%, #6d28d9 100%);
                color: white;
                text-align: center;
                text-decoration: none;
                border-radius: 8px;
                font-weight: 600;
                font-size: 16px;
                transition: transform 0.1s, opacity 0.2s;
                box-sizing: border-box;
            }
            .btn:hover { 
                opacity: 0.9;
            }
            .btn-secondary {
                display: flex;
                align-items: center;
                justify-content: center;
                width: 100%;
                padding: 14px;
                background: #f4f4f5;
                color: #27272a;
                text-align: center;
                text-decoration: none;
                border-radius: 8px;
                font-weight: 500;
                font-size: 15px;
                border: 1px solid #e4e4e7;
                transition: background 0.2s, transform 0.1s;
                box-sizing: border-box;
                cursor: pointer;
            }
            .btn-secondary:hover {
                background: #e4e4e7;
            }
            .btn-secondary:active { transform: scale(0.98); }
            
            .button-group {
                display: flex;
                flex-direction: column;
                gap: 12px;
                margin-bottom: 2rem;
            }
            
            .tips {  
                margin-top: 2rem; 
                font-size: 14px; 
                color: #71717a; 
                line-height: 1.5;
                border-top: 1px solid #e4e4e7; 
                padding-top: 1.5rem; 
                text-align: left;
                display: flex;
                align-items: flex-start;
                gap: 8px;
            }

            .tips strong {
                color: #27272a;
                font-weight: 500;
            }
            .logo {
                width: 72px;
                height: 72px;
                border-radius: 18px;
                margin-bottom: 1.25rem;
                box-shadow: 0 4px 12px rgba(0,0,0,0.08);
            }
        </style>
    </head>
    <body>
        <div class="paper">
            <img src="/logo.png" alt="MovieBox Logo" class="logo">
            <h1>MovieBox</h1>
            <p>Your self hosted Stremio addon is running successfully. Click below to add it to Stremio.</p>
            
            <div class="button-group">
                <a href="#" id="install-btn" class="btn">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-right: 8px; margin-top: -2px;">
                        <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
                        <polyline points="7 10 12 15 17 10"></polyline>
                        <line x1="12" y1="15" x2="12" y2="3"></line>
                    </svg>
                    Install to Stremio
                </a>
                
                <button id="copy-btn" class="btn-secondary">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-right: 8px; margin-top: -1px;">
                        <rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect>
                        <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>
                    </svg>
                    Copy Manifest URL
                </button>
            </div>
            
            <div class="tips">
                <div>
                    <strong>Tip:</strong> If the 1 click install fails, use the Copy button above and paste the URL directly into your Stremio search bar!
                </div>
            </div>
        </div>

        <script>
            // We just use the root manifest directly without configuration prefixes.
            const host = window.location.host;
            
            // Stremio protocol for the 1-click button
            const installUrl = 'stremio://' + host + '/manifest.json';
            document.getElementById('install-btn').href = installUrl;
            
            // Raw HTTP protocol for manual copy-pasting (bypasses Stremio port-stripping bugs)
            const rawUrl = window.location.protocol + '//' + host + '/manifest.json';
            
            // Handle Copy Button
            const copyBtn = document.getElementById('copy-btn');
            copyBtn.addEventListener('click', async () => {
                try {
                    await navigator.clipboard.writeText(rawUrl);
                    const originalHtml = copyBtn.innerHTML;
                    copyBtn.innerHTML = `
                        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#16a34a" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-right: 8px; margin-top: -1px;">
                            <polyline points="20 6 9 17 4 12"></polyline>
                        </svg>
                        <span style="color: #16a34a">Copied!</span>
                    `;
                    setTimeout(() => {
                        copyBtn.innerHTML = originalHtml;
                    }, 2000);
                } catch (err) {
                    console.error('Failed to copy!', err);
                }
            });
        </script>
    </body>
    </html>
    """

@app.get("/logo.png")
async def get_logo():
    logo_path = ASSETS_DIR / "logo.png"
    if not logo_path.is_file():
        raise HTTPException(status_code=404, detail="Logo not found")
    return FileResponse(str(logo_path), media_type="image/png")

@app.get("/health")
async def health_check():
    return {"status": "healthy"}


@app.get("/diag/h5b")
async def diag_h5b():
    import json as _json
    import time as _time
    import uuid as _uuid
    out = {}
    base = "https://h5-api.aoneroom.com"
    site = "https://moviebox01.com"
    ua = (
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
    )
    headers = {
        "Accept": "application/json",
        "Referer": site + "/",
        "Origin": site,
        "User-Agent": ua,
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
        "x-u-aid": str(_uuid.uuid4()),
        "x-fetc-url": b"h5sec\xa0",
        "x-fetch-thief": b"everyday\xa0",
    }
    hosts = [
        "https://h5-api.aoneroom.com",
        "https://h5-api.inmoviebox.com",
        "https://h5-api.inprovider.com",
        "https://h5-api6.aoneroom.com",
        "https://api.inmoviebox.com",
    ]
    async with httpx.AsyncClient(timeout=10, trust_env=False) as c:
        results = {}
        for host in hosts:
            item = {}
            try:
                hs = dict(headers)
                hs["Content-Type"] = "application/json"
                r = await c.post(
                    host + "/wefeed-h5api-bff/subject/search-suggest",
                    headers=hs,
                    content=b'{"keyword":"a","perPage":1}',
                )
                item["suggest"] = r.status_code
                tok = ""
                try:
                    tok = _json.loads(r.headers.get("x-user", "{}")).get("token", "")
                except Exception:
                    pass
                item["tok"] = bool(tok)
                if tok:
                    h2 = dict(headers)
                    h2["Content-Type"] = "application/json"
                    h2["Authorization"] = "Bearer " + tok
                    r2 = await c.post(
                        host + "/wefeed-h5api-bff/subject/search",
                        headers=h2,
                        content=_json.dumps(
                            {"keyword": "Inception", "page": 1, "perPage": 5, "subjectType": 0}
                        ).encode(),
                    )
                    item["search"] = r2.status_code
                    try:
                        d2 = r2.json()
                        item["items"] = len((d2.get("data") or {}).get("items") or [])
                    except Exception:
                        item["head"] = r2.text[:80]
            except Exception as e:
                item["err"] = str(e)[:100]
            results[host] = item
        # Also try spoofed Indian IP headers on the main host.
        try:
            hs = dict(headers)
            hs["Content-Type"] = "application/json"
            hs["X-Forwarded-For"] = "103.87.100.5"
            hs["X-Real-IP"] = "103.87.100.5"
            r = await c.post(
                base + "/wefeed-h5api-bff/subject/search-suggest",
                headers=hs,
                content=b'{"keyword":"a","perPage":1}',
            )
            tok = _json.loads(r.headers.get("x-user", "{}")).get("token", "")
            if tok:
                h2 = dict(hs)
                h2["Authorization"] = "Bearer " + tok
                r2 = await c.post(
                    base + "/wefeed-h5api-bff/subject/search",
                    headers=h2,
                    content=_json.dumps(
                        {"keyword": "Inception", "page": 1, "perPage": 5, "subjectType": 0}
                    ).encode(),
                )
                results["spoof-ip"] = {"search": r2.status_code, "head": r2.text[:100]}
        except Exception as e:
            results["spoof-ip"] = {"err": str(e)[:100]}
    return results


if __name__ == "__main__":
    import uvicorn
    logger.info(f"Starting MovieBox Addon on {settings.HOST}:{settings.PORT}")
    uvicorn.run(
        app,
        host=settings.HOST,
        port=settings.PORT,
        timeout_keep_alive=65,
    )
