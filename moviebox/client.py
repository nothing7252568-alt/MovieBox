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
        path = "/wefeed-mobile-bff/user-api/visitor-login"
        body = "{}"
        for base in self.host_pool:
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
                response = await self.client.post(url, headers=headers, content=body.encode())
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
        last_exception = None
        retry_statuses = {403, 406, 407, 429, 500, 502, 503, 504}
        
        for attempt in range(2):
            for base in self.host_pool:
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
                    if method == "GET":
                        response = await self.client.get(url, headers=headers)
                    else:
                        response = await self.client.post(url, headers=headers, content=body.encode() if body else b"")
                    
                    self._absorb_x_user(response.headers)
                    
                    if response.status_code not in retry_statuses:
                        self.active_base = base
                        return base, response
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
