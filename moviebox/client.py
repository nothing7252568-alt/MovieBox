import asyncio
import json
import time
from typing import Any, Dict, Optional, Tuple

import httpx

from config import settings
from logger import get_logger
from moviebox.crypto import (
    build_signed_headers,
    generate_client_info_and_ua,
    random_spoofed_ip,
)

logger = get_logger("moviebox.client")

HOST_POOL = [
    "https://api.inmoviebox.com",
    "https://api.aoneroom.com",
    "https://api6.aoneroom.com",
    "https://api5.aoneroom.com",
    "https://api4.aoneroom.com",
    "https://api4sg.aoneroom.com",
    "https://api3.aoneroom.com",
    "https://api.inprovider.com",
]
AUTH_TOKEN = None
# Shared guest token, kept fresh by the background keep-alive task and on-demand refresh.
_SHARED_TOKEN: str | None = None
_SHARED_TOKEN_TIME: float = 0.0

# Reusable httpx clients, one per proxy exit. Direct calls use the caller's own client.
_PROXY_CLIENTS: dict[str, httpx.AsyncClient] = {}


def _client_for_proxy(proxy: str | None, fallback: httpx.AsyncClient) -> httpx.AsyncClient:
    if not proxy:
        return fallback
    client = _PROXY_CLIENTS.get(proxy)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            proxy=proxy,
            timeout=settings.REQUEST_TIMEOUT,
            follow_redirects=True,
        )
        _PROXY_CLIENTS[proxy] = client
    return client


def _looks_blocked(resp: httpx.Response) -> bool:
    """Detect IP blocks that come as HTTP 200 with a body code."""
    if resp.status_code in (403, 406, 407, 429):
        return True
    try:
        if "json" in resp.headers.get("content-type", ""):
            data = resp.json()
            return isinstance(data, dict) and data.get("code") in (403, 406, 407, 429)
    except Exception:
        return False
    return False


class MovieBoxClient:
    def __init__(self):
        self.host_pool = HOST_POOL
        self.active_base = self.host_pool[0]
        self.client: httpx.AsyncClient | None = None
        self.runtime_token = _SHARED_TOKEN or AUTH_TOKEN
        self._token_time = _SHARED_TOKEN_TIME if _SHARED_TOKEN else 0.0
        self.user_agent, self.client_info = generate_client_info_and_ua()
        self.spoofed_ip = random_spoofed_ip()
        self.h5_token: str | None = None

    async def start(self):
        self.client = httpx.AsyncClient(
            timeout=settings.REQUEST_TIMEOUT,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=50, max_connections=100)
        )
        try:
            await self._ensure_token()
        except Exception as exc:
            logger.debug(f"Mobile token bootstrap failed, continuing with h5 API: {exc}")
        return self

    async def _login(self) -> bool:
        """Get a fresh guest token with the visitor-login endpoint."""
        from moviebox.proxypool import get_pool

        path = "/wefeed-mobile-bff/user-api/visitor-login"
        body = "{}"
        hosts = self.host_pool[:2] if get_pool().should_use_proxy() else self.host_pool
        for base in hosts:
            url = f"{base}{path}"
            headers = build_signed_headers(
                method="POST",
                url=url,
                body=body,
                auth_token=None,
                client_info=self.client_info,
                user_agent=self.user_agent,
                spoofed_ip=self.spoofed_ip,
            )
            try:
                response = await self.request_via_pool("POST", url, headers=headers, content=body.encode())
                self._absorb_x_user(response.headers)
                if response.status_code == 200:
                    data = response.json()
                    token = ((data.get("data") or {}).get("token")) if isinstance(data, dict) else None
                    if token:
                        global _SHARED_TOKEN, _SHARED_TOKEN_TIME
                        self.runtime_token = token
                        self._token_time = time.time()
                        _SHARED_TOKEN = token
                        _SHARED_TOKEN_TIME = self._token_time
                        self.active_base = base
                        return True
            except Exception as exc:
                logger.debug(f"visitor-login failed on {base}: {exc}")
        return False

    TOKEN_TTL = 600

    async def _ensure_token(self) -> None:
        global _SHARED_TOKEN, _SHARED_TOKEN_TIME
        if _SHARED_TOKEN and (time.time() - _SHARED_TOKEN_TIME) < self.TOKEN_TTL:
            self.runtime_token = _SHARED_TOKEN
            self._token_time = _SHARED_TOKEN_TIME
            return
        if self.runtime_token and (time.time() - self._token_time) < self.TOKEN_TTL:
            return
        if await self._login():
            return
        # Fallback: the tab-operating response also carries an x-user token.
        await self._request("GET", "/wefeed-mobile-bff/tab-operating?page=1&tabId=0&version=")

    async def close(self):
        if self.client:
            await self.client.aclose()

    async def request_via_pool(
        self,
        method: str,
        url: str,
        *,
        headers=None,
        content=None,
        timeout=None,
    ) -> httpx.Response:
        """Send one platform request. Try direct first; when the host IP is
        flagged (403/406/407), retry through a free proxy from the pool."""
        from moviebox.proxypool import get_pool

        pool = get_pool()
        # Login/tab bootstrap work directly from datacenter hosts; only the
        # content endpoints are IP/region blocked. Prefer direct for those two.
        prefer_direct = ("/user-api/visitor-login" in url) or ("/tab-operating" in url)
        attempts = []
        if pool.should_use_proxy() and not prefer_direct:
            attempts = ["proxy"] * 3 + ["direct"]
        else:
            attempts = ["direct"]
            if pool.has_proxies():
                attempts += ["proxy"] * 3

        last_exc = None
        last_resp = None
        tmo = timeout or settings.REQUEST_TIMEOUT
        proxy_tmo = min(tmo, 1.5)
        waited_for_pool = False

        # On blocked hosts, run proxy attempts in parallel to save time.
        if pool.should_use_proxy() and not prefer_direct and pool.has_proxies():
            proxies = []
            for _ in range(10):
                p = pool.pick()
                if p and p not in proxies:
                    proxies.append(p)
            if not proxies:
                proxies = []
                waited_for_pool = True
                p = await pool.wait_for_proxy(timeout=4.0)
                if p:
                    proxies.append(p)

            async def _try_proxy(proxy):
                nonlocal last_exc
                client = _client_for_proxy(proxy, self.client)
                t0 = time.time()
                try:
                    if method == "GET":
                        call = client.get(url, headers=headers, timeout=proxy_tmo)
                    else:
                        call = client.post(url, headers=headers, content=content, timeout=proxy_tmo)
                    resp = await asyncio.wait_for(call, timeout=proxy_tmo)
                except Exception as exc:
                    pool.mark_bad(proxy, "dead")
                    return (None, exc, proxy)
                blocked = _looks_blocked(resp)
                if blocked or resp.status_code >= 500:
                    pool.mark_bad(proxy, "block" if blocked else "dead")
                    return (resp, None, proxy)
                pool.mark_good(proxy, int((time.time() - t0) * 1000))
                return (resp, None, proxy)

            if proxies:
                results = await asyncio.gather(*[_try_proxy(p) for p in proxies], return_exceptions=True)
                for r in results:
                    if isinstance(r, Exception):
                        last_exc = r
                        continue
                    resp, exc, proxy = r
                    if exc is not None:
                        last_exc = exc
                        continue
                    if resp is not None and not _looks_blocked(resp) and resp.status_code < 500:
                        return resp
                    if resp is not None:
                        last_resp = resp

            # Direct fallback (usually blocked, but try once).
            try:
                client = _client_for_proxy(None, self.client)
                resp = await asyncio.wait_for(
                    client.get(url, headers=headers, timeout=tmo) if method == "GET"
                    else client.post(url, headers=headers, content=content, timeout=tmo),
                    timeout=tmo,
                )
                pool.note_direct(406 if _looks_blocked(resp) else resp.status_code)
                if not _looks_blocked(resp) and resp.status_code < 500:
                    return resp
                last_resp = resp
            except Exception as exc:
                last_exc = exc
        else:
            # Non-blocked host or prefer_direct: sequential direct-first.
            for kind in attempts:
                proxy = None
                if kind == "proxy":
                    if pool.has_proxies() and pool.healthy():
                        proxy = pool.pick()
                    elif not waited_for_pool:
                        waited_for_pool = True
                        proxy = await pool.wait_for_proxy(timeout=4.0)
                    elif pool.has_proxies():
                        proxy = pool.pick()
                    if not proxy:
                        continue
                client = _client_for_proxy(proxy, self.client)
                t0 = time.time()
                try:
                    if method == "GET":
                        call = client.get(url, headers=headers, timeout=proxy_tmo if proxy else tmo)
                    else:
                        call = client.post(url, headers=headers, content=content, timeout=proxy_tmo if proxy else tmo)
                    resp = await asyncio.wait_for(call, timeout=proxy_tmo if proxy else tmo)
                except Exception as exc:
                    last_exc = exc
                    if proxy:
                        pool.mark_bad(proxy, "dead")
                    continue
                blocked = _looks_blocked(resp)
                if proxy:
                    if blocked or resp.status_code >= 500:
                        pool.mark_bad(proxy, "block" if blocked else "dead")
                        last_resp = resp
                        continue
                    pool.mark_good(proxy, int((time.time() - t0) * 1000))
                    return resp
                else:
                    pool.note_direct(406 if blocked else resp.status_code)
                    if blocked or resp.status_code >= 500:
                        last_resp = resp
                        continue
                    return resp

        if last_resp is not None:
            return last_resp
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"All attempts exhausted for {method} {url}")

    def _absorb_x_user(self, headers: httpx.Headers) -> None:
        x_user = headers.get("x-user", "")
        if x_user:
            try:
                payload = json.loads(x_user)
                token = payload.get("token")
                if token:
                    global _SHARED_TOKEN, _SHARED_TOKEN_TIME
                    self.runtime_token = token
                    self._token_time = time.time()
                    _SHARED_TOKEN = token
                    _SHARED_TOKEN_TIME = self._token_time
            except Exception:
                pass

    async def _request(self, method: str, path_and_query: str, body: str | None = None) -> tuple[str, httpx.Response]:
        from moviebox.proxypool import get_pool

        last_exception = None
        retry_statuses = {403, 406, 407, 429, 500, 502, 503, 504}
        use_proxy = get_pool().should_use_proxy()
        hosts = [self.active_base] if use_proxy else self.host_pool
        rounds = 1 if use_proxy else 2

        for attempt in range(rounds):
            for base in hosts:
                url = f"{base}{path_and_query}"
                headers = build_signed_headers(
                    method=method,
                    url=url,
                    body=body,
                    auth_token=self.runtime_token,
                    client_info=self.client_info,
                    user_agent=self.user_agent,
                    spoofed_ip=self.spoofed_ip
                )
                try:
                    response = await self.request_via_pool(
                        method,
                        url,
                        headers=headers,
                        content=body.encode() if body else b"",
                    )
                    
                    self._absorb_x_user(response.headers)
                    
                    if response.status_code not in retry_statuses:
                        self.active_base = base
                        return base, response
                    if get_pool().should_use_proxy():
                        # The block is host-agnostic and the proxy path was
                        # already tried inside request_via_pool. Trying the
                        # other hosts would only add 3 proxy timeouts each.
                        raise RuntimeError(
                            f"Blocked for {path_and_query} (status {response.status_code})"
                        )
                except httpx.TransportError as exc:
                    last_exception = exc
            
            if attempt == 0:
                import asyncio
                await asyncio.sleep(0.3)
                
        raise RuntimeError(f"All hosts exhausted for {path_and_query}. Last error: {last_exception}")

    @staticmethod
    def _is_expired_token(response: httpx.Response) -> bool:
        if response.status_code == 401:
            return True
        try:
            data = response.json()
        except Exception:
            return False
        return isinstance(data, dict) and data.get("code") in (401, 441)

    async def get(self, path: str) -> dict[str, Any]:
        _, response = await self._request("GET", path)
        if self._is_expired_token(response) and await self._login():
            _, response = await self._request("GET", path)
        return self._process_response(response)

    async def post(self, path: str, json_data: dict) -> dict[str, Any]:
        body = json.dumps(json_data)
        _, response = await self._request("POST", path, body=body)
        if self._is_expired_token(response) and await self._login():
            _, response = await self._request("POST", path, body=body)
        return self._process_response(response)
        
    def _process_response(self, response: httpx.Response) -> dict[str, Any]:
        data = response.json()
        # Message can be "ok" or "success" depending on the endpoint.
        if isinstance(data, dict) and data.get("code", 1) == 0:
            return data.get("data", {})
        raise ValueError(f"API Error: {data}")
