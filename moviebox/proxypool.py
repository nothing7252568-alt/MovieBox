"""Auto-refreshed free HTTP proxy pool for the MovieBox platform API.

Cloud/datacenter hosts (BeamUp, Render, Fly) are often flagged by the
MovieBox API: direct calls answer 403/406/407. This module keeps a small
bench of working free HTTP proxies and hands one out per API request, so
the addon still returns streams when the host IP is blocked.

Only the small platform API calls go through the proxy. Media URLs are still
proxied directly by the addon itself.
"""

import asyncio
import json
import random
import re
import time
from pathlib import Path

import httpx

from logger import get_logger

logger = get_logger("moviebox.proxypool")

H5_API = "https://h5-api.aoneroom.com"
H5_SITE = "https://moviebox01.com"
H5_UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
)
POOL_FILE = Path(__file__).resolve().parent.parent / "moviebox_pool.json"
SEED_FILE = Path(__file__).resolve().parent.parent / "moviebox_pool_seed.json"

DEFAULT_SOURCES = [
    "https://api.proxyscrape.com/v4/free-proxy-list/get"
    "?request=display_proxies&proxy_format=protocolipport&format=text",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.txt",
    "https://raw.githubusercontent.com/proxmint/free-proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http.txt",
    "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt",
    "https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/proxies.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
    "https://www.proxy-list.download/api/v1/get?type=http&country=IN",
    "https://www.proxy-list.download/api/v1/get?type=https&country=IN",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&proxy_format=protocolipport&format=text&country=in",
]

SAMPLE = 300
CONCURRENCY = 40
BOOT_TARGET = 12
REFRESH_DEADLINE = 25.0
BAD_DEAD = 90.0
BAD_BLOCK = 300.0


def _h5_headers() -> dict:
    return {
        "User-Agent": H5_UA,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Referer": H5_SITE + "/",
        "Origin": H5_SITE,
    }


def _parse_proxy_list(text: str) -> list[str]:
    out = []
    for line in str(text or "").replace("\r", "").splitlines():
        u = line.strip()
        if u.startswith("http://"):
            out.append(u)
        elif "://" not in u and re.match(r"^\d{1,3}(\.\d{1,3}){3}:\d+$", u):
            out.append("http://" + u)
    return out


async def _probe(proxy: str) -> int | None:
    """Verify a proxy on the H5 search flow: token mint + search items."""
    t0 = time.time()
    try:
        async with httpx.AsyncClient(
            proxy=proxy, timeout=3.0, trust_env=False, follow_redirects=True
        ) as c:
            headers = _h5_headers()
            r = await c.post(
                H5_API + "/wefeed-h5api-bff/subject/search-suggest",
                headers=headers,
                content=b'{"keyword":"a","perPage":1}',
            )
            if r.status_code >= 400:
                return None
            tok = ""
            try:
                tok = json.loads(r.headers.get("x-user", "{}")).get("token", "")
            except Exception:
                tok = ""
            if not tok:
                return None
            t1 = time.time()
            h2 = _h5_headers()
            h2["Authorization"] = "Bearer " + tok
            r2 = await c.post(
                H5_API + "/wefeed-h5api-bff/subject/search",
                headers=h2,
                content=json.dumps(
                    {"keyword": "Inception", "page": 1, "perPage": 3, "subjectType": 0}
                ).encode(),
                timeout=3.5,
            )
            if r2.status_code >= 400:
                return None
            d = r2.json()
            if int(d.get("code") or 0) != 0:
                return None
            items = ((d.get("data") or {}).get("items")) or []
            if not items:
                return None
            # Also verify the play endpoint works (streams), not just search.
            it = items[0] if isinstance(items[0], dict) else {}
            sid = it.get("subjectId") or it.get("subject_id")
            dp = it.get("detailPath") or ""
            if sid:
                t2 = time.time()
                play_url = H5_API + "/wefeed-h5api-bff/subject/play?subjectId=" + str(sid) + "&se=0&ep=0&detailPath=" + str(dp) + "&streamSignType=1"
                r3 = await c.get(play_url, headers=h2, timeout=3.5)
                if r3.status_code >= 400:
                    return None
                try:
                    d3 = r3.json()
                except Exception:
                    return None
                if int(d3.get("code") or 0) != 0:
                    return None
                streams = (d3.get("data") or {}).get("streams") or []
                if not streams:
                    return None
            return int((time.time() - t1) * 1000)
    except Exception:
        return None


class ProxyPool:
    def __init__(self):
        self.proxies: list[str] = []
        self.bad: dict[str, float] = {}
        self.stats: dict[str, dict] = {}
        self.inflight: dict[str, int] = {}
        self.last_ok: dict[str, float] = {}
        self.sticky: tuple[str | None, float] = (None, 0.0)
        self.direct_blocked = False
        self.refreshing = False
        self.last_refresh = 0.0
        self._loaded = False
        self._started = False
        self._refresh_task: asyncio.Task | None = None
        self._loop_task: asyncio.Task | None = None
        self._empty_wait_until = 0.0

    # ---- state ----
    def load(self):
        if self._loaded:
            return
        self._loaded = True
        for path in (SEED_FILE, POOL_FILE):
            try:
                arr = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            for x in arr if isinstance(arr, list) else []:
                raw = str((x or {}).get("px") if isinstance(x, dict) else (x or "")).strip()
                if not raw:
                    continue
                u = raw if raw.startswith("http") else "http://" + raw
                if u not in self.proxies:
                    self.proxies.append(u)
                if isinstance(x, dict) and x.get("ms"):
                    self.stats.setdefault(u, {"ok": 0, "fail": 0, "lat": None})["lat"] = int(x["ms"])
        # Do not trust a seed proxy as sticky: it may be dead or slow.

    def save(self):
        try:
            now = time.time()
            rows = []
            for u in self.proxies:
                if self.bad.get(u, 0.0) > now:
                    continue
                if not re.match(r"^http://[\w.\-]+:\d{2,5}$", u):
                    continue
                st = self.stats.get(u) or {}
                rows.append({"px": u[len("http://"):], "ms": int(st.get("lat") or 1500)})
            if len(rows) < 4:
                return
            rows.sort(key=lambda r: r["ms"])
            tmp = POOL_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(rows[:120]), encoding="utf-8")
            tmp.replace(POOL_FILE)
        except Exception:
            pass

    def healthy(self) -> list[str]:
        now = time.time()
        return [u for u in self.proxies if self.bad.get(u, 0.0) <= now]

    def has_proxies(self) -> bool:
        return bool(self.proxies)

    def should_use_proxy(self) -> bool:
        return self.direct_blocked and bool(self.proxies)

    def note_direct(self, status: int):
        # Once the platform answers a content call with a block status, keep
        # using the proxy pool. A successful direct login does not mean the
        # search endpoints are reachable directly.
        if status in (403, 406, 407):
            self.direct_blocked = True
            self.ensure_refresh()

    def mark_good(self, u: str, ms: int, sticky: bool = True):
        if not u:
            return
        now = time.time()
        st = self.stats.setdefault(u, {"ok": 0, "fail": 0, "lat": None})
        st["ok"] += 1
        st["lat"] = int(ms) if st["lat"] is None else int(0.6 * st["lat"] + 0.4 * int(ms))
        self.bad.pop(u, None)
        self.last_ok[u] = now
        if sticky:
            self.sticky = (u, now + 45)

    def mark_bad(self, u: str, kind: str = "dead"):
        if not u:
            return
        now = time.time()
        dur = BAD_BLOCK if kind == "block" else BAD_DEAD
        self.bad[u] = max(self.bad.get(u, 0.0), now + dur)
        st = self.stats.setdefault(u, {"ok": 0, "fail": 0, "lat": None})
        st["fail"] += 1
        if self.sticky[0] == u:
            self.sticky = (None, 0.0)
        if len(self.healthy()) < 2 and not self.refreshing:
            self.ensure_refresh()

    def _pick_healthy(self) -> str | None:
        healthy = self.healthy()
        if not healthy:
            return None
        now = time.time()
        st, until = self.sticky
        if st and st in healthy and until > now:
            return st

        def lat(u: str) -> int:
            return int((self.stats.get(u) or {}).get("lat") or 1200)

        eligible = [u for u in healthy if lat(u) <= 2000]
        pool = eligible or healthy
        top = sorted(pool, key=lat)[:4]
        top.sort(key=lambda u: self.inflight.get(u, 0))
        return top[0] if len(top) == 1 else random.choice(top[:2])

    def pick(self) -> str | None:
        u = self._pick_healthy()
        if u:
            return u
        if self.proxies:
            return min(self.proxies, key=lambda x: self.bad.get(x, 0.0))
        return None

    # ---- refresh ----
    def ensure_refresh(self):
        if self.refreshing:
            return
        if time.time() - self.last_refresh < 15:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._refresh_task = loop.create_task(self.refresh())

    async def wait_for_proxy(self, timeout: float = 10.0) -> str | None:
        u = self._pick_healthy()
        if u:
            return u
        now = time.time()
        self.ensure_refresh()
        if not self.has_proxies() and now < self._empty_wait_until:
            return None
        deadline = now + timeout
        if not self.has_proxies():
            self._empty_wait_until = now + 5.0
        while time.time() < deadline:
            u = self._pick_healthy()
            if u:
                return u
            await asyncio.sleep(0.25)
        if self.has_proxies():
            return self.pick()
        return None

    async def _fetch_lists(self) -> list[str]:
        async def one(c: httpx.AsyncClient, url: str) -> list[str]:
            try:
                r = await c.get(url, timeout=10.0)
                if r.status_code >= 400:
                    return []
                return _parse_proxy_list(r.text)
            except Exception:
                return []

        async with httpx.AsyncClient(timeout=10.0, trust_env=False, follow_redirects=True) as c:
            chunks = await asyncio.gather(*(one(c, u) for u in DEFAULT_SOURCES))
        return [u for chunk in chunks for u in chunk]

    async def refresh(self):
        if self.refreshing:
            return
        self.refreshing = True
        self.last_refresh = time.time()
        t0 = time.time()
        try:
            now = time.time()
            prev_healthy = [u for u in self.proxies if self.bad.get(u, 0.0) <= now]
            fresh = await self._fetch_lists()
            seen = set()
            cand: list[str] = []
            for u in prev_healthy[:120] + fresh:
                if u and u not in seen:
                    seen.add(u)
                    cand.append(u)
            if len(cand) > SAMPLE:
                keep = prev_healthy[:120]
                rest = [u for u in cand if u not in set(keep)]
                random.shuffle(rest)
                cand = (keep + rest)[:SAMPLE]

            sem = asyncio.Semaphore(CONCURRENCY)
            good: list[tuple[str, int]] = []
            tasks: set[asyncio.Task] = set()
            it = iter(cand)

            async def run_one(u: str):
                async with sem:
                    return u, await _probe(u)

            def fill():
                while len(tasks) < CONCURRENCY * 2 and len(good) < BOOT_TARGET:
                    try:
                        u = next(it)
                    except StopIteration:
                        return
                    tasks.add(asyncio.create_task(run_one(u)))

            fill()
            deadline = time.time() + REFRESH_DEADLINE
            while tasks and len(good) < BOOT_TARGET and time.time() < deadline:
                done, pending = await asyncio.wait(
                    tasks, timeout=min(0.5, max(0.05, deadline - time.time())),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                tasks = set(pending)
                for t in done:
                    try:
                        u, ms = t.result()
                    except Exception:
                        continue
                    if ms is not None:
                        good.append((u, ms))
                        self.mark_good(u, ms, sticky=False)
                        if u not in self.proxies:
                            self.proxies.append(u)
                fill()
            for t in tasks:
                t.cancel()
            if good:
                order = {u: ms for u, ms in good}
                self.proxies.sort(key=lambda u: order.get(u, (self.stats.get(u) or {}).get("lat") or 99999))
                # Keep the good ones first, then previous healthy as backup.
                top = [u for u, _ in sorted(good, key=lambda x: x[1])]
                rest = [u for u in prev_healthy if u not in top]
                self.proxies = (top + rest)[:120]
                self.save()
            logger.info(
                "Proxy pool refresh: candidates=%d good=%d pool=%d time=%.1fs",
                len(cand), len(good), len(self.healthy()), time.time() - t0,
            )
        except Exception as exc:
            logger.debug(f"Proxy pool refresh failed: {exc}")
        finally:
            self.refreshing = False

    # ---- lifecycle ----
    def start(self):
        if self._started:
            return
        self._started = True
        self.load()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._loop_task = loop.create_task(self._loop())
        if not self.healthy():
            self.ensure_refresh()

    async def _loop(self):
        while True:
            try:
                now = time.time()
                if not self.refreshing:
                    if len(self.healthy()) < 6 and now - self.last_refresh > 20:
                        self.ensure_refresh()
                    elif now - self.last_refresh > 240:
                        self.ensure_refresh()
            except Exception:
                pass
            await asyncio.sleep(20)


_pool: ProxyPool | None = None


def get_pool() -> ProxyPool:
    global _pool
    if _pool is None:
        _pool = ProxyPool()
    return _pool
