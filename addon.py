"""
MovieBox — a Stremio addon backed by movieboxonline.net.

ZERO-MEDIA-BYTES RULE
    This server (Render free tier) only ever emits SMALL TEXT: addon JSON,
    HLS playlists (.m3u8), DASH manifests (.mpd) and WebVTT subtitles —
    every response is KB-scale and gzip-compressed when the client allows.
    Video/audio segments are NEVER proxied: players fetch them straight
    from the platform's CloudFront CDN with per-URL signed queries that
    this addon derives from the platform's own CloudFront cookies.

SECTIONS
    1. config            constants, branding, hosts
    2. utilities         TTL caches, formatting helpers
    3. platform api      token bootstrap + signed mobile api_call + search
    4. metadata          cinemeta / imdb / tmdb title matching
    5. catalogs          removed — streams only, no shelves
    6. cdn / dash        CloudFront cookie parsing, MPD parsing, trimming,
                         rewritten DASH manifests (signed absolute URLs)
    7. hls               stateless playlists built from the MPD timeline
    8. subtitles         mobile caption endpoint + web fallback, SRT->VTT
    9. stream cards      per-dub card building, caching, pre-warming
   10. landing page      install / usage html
   11. http server       routes, gzip, CORS, cache headers
   12. keep-alive        anti-sleep pinger
"""

import base64
import gzip
import hashlib
import io
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
import uuid
import random
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urlencode, quote, unquote

import requests

# --------------------------------------------------------------------------
# 1. config — branding, hosts, tuning
# --------------------------------------------------------------------------
VERSION = "1.8.0"
BRAND = "MovieBox"
PORT = int(os.environ.get("PORT", "7000"))
PUBLIC_URL = os.environ.get("MOVIEBOX_PUBLIC_URL", "https://aef24bf329f9-moviebox.baby-beamup.club").rstrip("/")
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "adc48d20c0956934fb224de5c40bb85d")
# Optional egress rotation (v1.6.4): set MOVIEBOX_PROXY to a proxy URL —
# typically a *rotating residential gateway* like
# "http://user:pass@gate.provider.tld:7000" — and every platform-API call
# (tab-operating bootstrap / search / play-info / captions) egresses through
# it, so the platform sees the proxy's rotating exit IP instead of Render's
# shared, volume-flagged one. Absent/empty (default) = direct connections,
# behavior identical to v1.6.3. TMDB / Cinemeta / IMDb / media CDN always
# stay direct (they are not flagged), which keeps per-GB proxy cost near
# zero: only small signed JSON + subtitle text ever crosses the proxy
# (media bytes are 302'd straight to the client — zero-media design).
# v1.6.7: MOVIEBOX_PROXY_LIST = comma-separated proxy URLs (e.g. the 10
# Webshare free proxies "http://user:pass@ip:port,..."). Each platform call
# picks a random URL; on failure the retry loop rotates to a fresh exit IP.
# Pool mode overrides MOVIEBOX_PROXY (single) and SCRAPEDO_TOKEN (scrape.do)
# for every non-tab-operating path; tab-operating always stays direct (its
# auth token arrives in a response header proxies must not touch).
_PROXY_RAW_LIST = os.environ.get("MOVIEBOX_PROXY_LIST", "").strip()
_PROXY_URLS = [u.strip() for u in _PROXY_RAW_LIST.split(",") if u.strip()] if _PROXY_RAW_LIST else []
_PROXY_URL = os.environ.get("MOVIEBOX_PROXY", "").strip()
_PLAT_PROXIES = ({"http": _PROXY_URL, "https": _PROXY_URL} if _PROXY_URL else None)
# v1.6.8: auto-refreshed FREE proxy pool — no signup, no key, no bandwidth
# cap. MOVIEBOX_PROXY_SOURCE is a public plain-text list URL (default:
# ProxyScrape v4, ~1800 mixed-protocol proxies the provider refreshes
# continuously). A daemon thread re-fetches it every 10 min, samples the
# http:// entries (socks entries are skipped — no PySocks dependency),
# probes CONNECT-aliveness in parallel and caches up to 12 alive URLs.
# Free proxies are untrusted intermediaries; platform calls are read-only
# catalog fetches and the anonymous token re-bootstraps on failure, which
# bounds the blast radius of a hostile exit.
_DEFAULT_POOL_SRCS = [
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
]
_RAW_POOL_SRC = os.environ.get("MOVIEBOX_PROXY_SOURCE", "").strip()
_FREE_POOL_SRCS = ([u.strip() for u in _RAW_POOL_SRC.split(",") if u.strip()]
                   if _RAW_POOL_SRC else _DEFAULT_POOL_SRCS)
_FREE_POOL = [[]]                   # alive free proxies (auto-refreshed)
_FREE_POOL_TS = [0.0]               # last refresh start (throttle: 4 min)
_FREE_POOL_INFO = {}                # last refresh summary (shown by /health)
_FREE_POOL_LOCK = threading.Lock()
_FREE_POOL_ON = [False]             # enabled only when run as a server
# Pool settings mirror the proven NETHEX bench: 9 public lists, 300 sample,
# boot target 48, bench cap 120, 20 concurrent probes (v1.8.0).
_POOL_BENCH_MAX = max(32, int(os.environ.get("MOVIEBOX_BENCH_MAX", "120") or 120))
_POOL_BOOT_TARGET = max(16, int(os.environ.get("MOVIEBOX_BOOT_TARGET", "48") or 48))
_POOL_SAMPLE = max(100, int(os.environ.get("MOVIEBOX_SAMPLE", "300") or 300))
_POOL_CONC = max(4, int(os.environ.get("MOVIEBOX_CONC", "20") or 20))
_POOL_VERIFY_GAP = 60
_POOL_TRAIN_MS = 15000
_POOL_FILE = os.environ.get(
    "MOVIEBOX_POOL_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "moviebox_pool.json"))
# Learned exit state: block (403/406) benched 5 min, dead/fail 90 s. The
# checker wave re-admits an exit as soon as a real H5 call works again.
_POOL_BAD = {}                      # url -> benched-until ts
_POOL_STICKY = [None, 0.0]          # last good url, sticky-until ts (45 s)
_POOL_TLS = threading.local()       # per-thread current pool url + req t0
_POOL_REBUILD_TS = [0.0]            # last dry-pool rebuild spawn
_POOL_STATS = {}                    # url -> {"ok": n, "fail": n, "lat": ms}
_POOL_LASTOK = {}                   # url -> last proven-good ts
_POOL_INFLIGHT = {}                 # url -> active request count
_H5_PROXY = [None]                  # last exit that answered the web BFF
_H5_POOL = [[]]                     # exits verified on the real H5 search call
_H5_BENCH_JWT = [None, 0.0]         # token minted by the bench probe
_H5_ROUTE = {}                      # route path -> (exit, sticky-until ts)
_REFRESH_BUSY = [False]
_TRAIN_BUSY = [False]
_POOL_CHECK_INFO = {}

def _pool_all():
    """Fallback pool: the auto-refreshed FREE pool is PRIMARY (user
    preference — no bandwidth caps, self-refreshing); env MOVIEBOX_PROXY_LIST
    URLs are an emergency backup used only while the free pool is empty."""
    free = [u for u in _FREE_POOL[0] if u]
    if free:
        return list(dict.fromkeys(free))
    seen, out = set(), []
    for u in _PROXY_URLS:
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out

def _pool_healthy():
    now = time.time()
    return [u for u in _pool_all() if _POOL_BAD.get(u, 0.0) <= now]

def _pool_pick(spread=False):
    """Pool URL as a requests proxies= dict, TRAINED: eligible exits need a
    live EWMA of 1500 ms or less; pick spreads load across the 4 fastest by
    in-flight count. Falls back to any healthy exit, then the least-bad one."""
    now = time.time()
    with _FREE_POOL_LOCK:
        sticky = _POOL_STICKY[0] if _POOL_STICKY[1] > now else None
        bad = {u for u, t in _POOL_BAD.items() if t > now}
        inflight = dict(_POOL_INFLIGHT)
    allp = _pool_all()
    healthy = [u for u in allp if u not in bad]

    def _lat(u):
        st = _POOL_STATS.get(u) or {}
        return st.get("lat") if st.get("lat") is not None else 1200

    eligible = [u for u in healthy if _lat(u) <= 1500]
    u = None
    if sticky and not spread and (sticky in healthy or (sticky in allp and not healthy)):
        u = sticky
    elif eligible:
        top = sorted(eligible, key=_lat)[:4]
        top.sort(key=lambda x: inflight.get(x, 0))
        u = top[0] if len(top) == 1 else random.choice(top[:2])
    elif healthy:
        u = min(healthy, key=lambda x: inflight.get(x, 0))
    elif allp:
        # everything benched: try the least-recently benched exit
        u = min(allp, key=lambda x: _POOL_BAD.get(x, 0.0))
    else:
        u = "http://127.0.0.1:9"
    old = getattr(_POOL_TLS, "url", None)
    if old and old != u:
        with _FREE_POOL_LOCK:
            _POOL_INFLIGHT[old] = max(0, _POOL_INFLIGHT.get(old, 0) - 1)
    _POOL_TLS.url = u
    _POOL_TLS.t_req = time.time()
    with _FREE_POOL_LOCK:
        _POOL_INFLIGHT[u] = _POOL_INFLIGHT.get(u, 0) + 1
    return {"http": u, "https": u}


def _pool_mark_good(u, ms=None):
    """Record a proven-good exit: EWMA latency, clear bench, refresh time."""
    if not u:
        return
    now = time.time()
    if ms is None:
        ms = 1000
    with _FREE_POOL_LOCK:
        st = _POOL_STATS.setdefault(u, {"ok": 0, "fail": 0, "lat": None})
        st["ok"] += 1
        st["lat"] = int(ms) if st["lat"] is None else int(0.6 * st["lat"] + 0.4 * int(ms))
        _POOL_BAD.pop(u, None)
        _POOL_LASTOK[u] = now
        _POOL_STICKY[0], _POOL_STICKY[1] = u, now + 45


def _pool_mark_bad(u, kind="dead"):
    """Record a failed exit: blocked (403/406) benched 5 min, dead 90 s."""
    if not u:
        return
    now = time.time()
    dur = 300 if kind == "block" else 90
    with _FREE_POOL_LOCK:
        st = _POOL_STATS.setdefault(u, {"ok": 0, "fail": 0, "lat": None})
        st["fail"] += 1
        _POOL_BAD[u] = max(_POOL_BAD.get(u, 0.0), now + dur)
        if _H5_PROXY[0] == u:
            _H5_PROXY[0] = None
        if _POOL_STICKY[0] == u:
            _POOL_STICKY[0] = None
        for rk in [k for k, v in _H5_ROUTE.items() if v[0] == u]:
            _H5_ROUTE.pop(rk, None)
    # pool running dry -> rebuild it soon in the background (throttled)
    if (_FREE_POOL_ON[0] and len(_pool_healthy()) < 3
            and now - _POOL_REBUILD_TS[0] > 30):
        _POOL_REBUILD_TS[0] = now
        threading.Thread(target=_free_pool_refresh, daemon=True).start()


def _pool_note(kind, ms=None):
    """Learn from the outcome of this thread's last pool transport."""
    u = getattr(_POOL_TLS, "url", None)
    if not u:
        return
    if ms is None:
        ms = int((time.time() - getattr(_POOL_TLS, "t_req", time.time())) * 1000)
    _POOL_TLS.url = None
    with _FREE_POOL_LOCK:
        _POOL_INFLIGHT[u] = max(0, _POOL_INFLIGHT.get(u, 0) - 1)
    if kind == "good":
        _pool_mark_good(u, ms)
    else:
        _pool_mark_bad(u, "block" if kind == "block" else "dead")

def _platform_probe(u, timeout=8):
    """Light signed tab-operating GET through candidate exit `u`.
    Returns (kind, latency_ms): ("good", ms) | ("block", None) |
    ("dead", None) | (None, None = answered but unusable status)."""
    t0 = time.time()
    try:
        purl = API_HOSTS[0] + "/wefeed-mobile-bff/tab-operating?page=1&tabId=0&version="
        ts = int(time.time() * 1000)
        rr = requests.get(purl, timeout=timeout, proxies={"http": u, "https": u},
                          headers={
                              "User-Agent": UA_APP,
                              "Accept": "application/json",
                              "Content-Type": "application/json",
                              "X-Client-Token": _x_client_token(ts),
                              "x-tr-signature": _x_tr_signature("GET", purl, None, ts),
                              "X-Client-Info": _client_info(),
                              "X-Client-Status": "0",
                              "X-M-Version": "11.7.0",
                          })
        if rr.status_code < 400:
            return "good", int((time.time() - t0) * 1000)
        if rr.status_code in (403, 406):
            return "block", None
        return None, None
    except Exception:
        return "dead", None

def _fetch_proxy_list(url):
    """One public proxy list -> normalized http:// URLs (bad source = empty)."""
    out = []
    try:
        r = requests.get(url, timeout=10)
        if r.status_code >= 400:
            return out
        for line in r.text.replace("\r", "").splitlines():
            u = line.strip()
            if u.startswith("http://"):
                out.append(u)
            elif ("://" not in u
                  and re.match(r"^\d{1,3}(\.\d{1,3}){3}:\d+$", u)):
                out.append("http://" + u)
    except Exception:
        pass
    return out


def _pool_load():
    """Seed the bench from the last saved verified list (fast cold boot)."""
    try:
        with open(_POOL_FILE, "r") as f:
            arr = json.load(f)
        out = []
        for x in arr if isinstance(arr, list) else []:
            px = str((x or {}).get("px") or x or "").strip()
            if not px:
                continue
            u = px if px.startswith("http") else "http://" + px
            if re.match(r"^http://[\w.\-]+:\d{2,5}$", u) and u not in out:
                out.append(u)
        if not out:
            return
        with _FREE_POOL_LOCK:
            _FREE_POOL[0] = out[:_POOL_BENCH_MAX]
            _H5_POOL[0] = out[:_POOL_BENCH_MAX]
            for x in arr:
                px = str((x or {}).get("px") or "").strip()
                u = px if px.startswith("http") else ("http://" + px if px else "")
                if u:
                    st = _POOL_STATS.setdefault(u, {"ok": 0, "fail": 0, "lat": None})
                    st["lat"] = int((x or {}).get("ms") or 1500)
            if out:
                _H5_PROXY[0] = out[0]
    except Exception:
        pass


def _pool_save():
    """Write the verified bench so the next boot starts warm."""
    try:
        now = time.time()
        rows = []
        with _FREE_POOL_LOCK:
            src = list(_H5_POOL[0]) or list(_FREE_POOL[0])
            for u in src:
                if _POOL_BAD.get(u, 0.0) > now:
                    continue
                if not u.startswith("http://"):
                    continue
                if not re.match(r"^http://[\w.\-]+:\d{2,5}$", u):
                    continue
                st = _POOL_STATS.get(u) or {}
                rows.append({"px": u[len("http://"):],
                             "ms": int(st.get("lat") or 1500)})
        if len(rows) < 6:
            return
        rows.sort(key=lambda x: x["ms"])
        rows = rows[:_POOL_BENCH_MAX]
        tmp = _POOL_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(rows, f)
        os.replace(tmp, _POOL_FILE)
    except Exception:
        pass


def _free_pool_refresh():
    """Fetch 9 public proxy lists, sample up to 300 http:// exits and probe
    them against the REAL H5 flow (token mint + search items). Publishes the
    verified bench live as exits pass and saves it for the next boot."""
    now = time.time()
    with _FREE_POOL_LOCK:
        prev = list(_H5_POOL[0])
        bad = {u for u, t in _POOL_BAD.items() if t > now}
    good_now = len([u for u in prev if u not in bad])
    gap = 60 if good_now < 8 else 240
    if (not _FREE_POOL_SRCS) or (now - _FREE_POOL_TS[0] < gap) or _REFRESH_BUSY[0]:
        return
    _REFRESH_BUSY[0] = True
    _FREE_POOL_TS[0] = now
    t0 = time.time()
    try:
        with ThreadPoolExecutor(max_workers=len(_FREE_POOL_SRCS)) as ex:
            chunks = list(ex.map(_fetch_proxy_list, _FREE_POOL_SRCS))
        fresh = [u for chunk in chunks for u in chunk]
        seen = set()
        cand = []
        # Seed: saved/previous exits first (fast re-verify), then fresh sample.
        seed = [u for u in prev if u not in bad][:_POOL_BENCH_MAX]
        for u in seed:
            if u and u not in seen:
                seen.add(u); cand.append(u)
        fresh_u = list(dict.fromkeys(u for u in fresh if u not in seen))
        fetched = len(fresh_u)
        random.shuffle(fresh_u)
        need = max(0, _POOL_SAMPLE - len(cand))
        for u in fresh_u[:need]:
            seen.add(u); cand.append(u)
        probed = len(cand)
        good = []
        deadline = time.time() + 35.0
        ex = ThreadPoolExecutor(max_workers=_POOL_CONC)
        it = iter(cand)
        futs = {}

        def _fill():
            while len(futs) < _POOL_CONC * 2 and len(good) < _POOL_BOOT_TARGET:
                try:
                    u = next(it)
                except StopIteration:
                    break
                futs[ex.submit(_h5_probe, u, 3)] = u

        _fill()
        try:
            while futs and len(good) < _POOL_BOOT_TARGET and time.time() < deadline:
                left = deadline - time.time()
                if left <= 0:
                    break
                done, _ = wait(futs, timeout=min(left, 0.5),
                               return_when=FIRST_COMPLETED)
                for f in done:
                    futs.pop(f, None)
                    try:
                        res = f.result()
                    except Exception:
                        res = None
                    if res:
                        u2, _tok, ms = res
                        _pool_mark_good(u2, ms)
                        good.append((u2, ms))
                _fill()
                if len(good) >= 8 and int((time.time() - t0) * 1000) % 5000 < 500:
                    # progressive publish: usable pool before the pass ends
                    g = sorted(good, key=lambda x: x[1])
                    with _FREE_POOL_LOCK:
                        newp = [u for u, _ in g]
                        for u in prev:
                            if u not in newp and u not in bad:
                                newp.append(u)
                        _FREE_POOL[0] = newp[:_POOL_BENCH_MAX]
                        _H5_POOL[0] = newp[:_POOL_BENCH_MAX]
                        if _H5_POOL[0] and not _H5_PROXY[0]:
                            _H5_PROXY[0] = _H5_POOL[0][0]
        finally:
            for f in futs:
                f.cancel()
            ex.shutdown(wait=False)
        good.sort(key=lambda x: x[1])
        gurls = [u for u, _ in good]
        with _FREE_POOL_LOCK:
            newp = list(gurls)
            for u in prev:
                if u not in newp and u not in bad:
                    newp.append(u)
            newp = newp[:_POOL_BENCH_MAX]
            _FREE_POOL[0] = newp
            _H5_POOL[0] = newp
            if newp:
                health = [u for u in newp if u not in bad]
                if health:
                    _H5_PROXY[0] = health[0]
        info = {"t": time.strftime("%H:%M:%S"),
                "sources": len(_FREE_POOL_SRCS),
                "fetched": fetched, "probed": probed,
                "target": _POOL_BOOT_TARGET, "verified": len(good)}
        with _FREE_POOL_LOCK:
            info["alive"] = len(_FREE_POOL[0])
            info["h5"] = len(_H5_POOL[0])
            info["healthy"] = len([u for u in _H5_POOL[0]
                                   if _POOL_BAD.get(u, 0.0) <= time.time()])
        info["ms"] = int((time.time() - t0) * 1000)
        _FREE_POOL_INFO.clear()
        _FREE_POOL_INFO.update(info)
        _pool_save()
    except Exception as e:
        _FREE_POOL_INFO.clear()
        _FREE_POOL_INFO.update({"t": time.strftime("%H:%M:%S"),
                                "sources": len(_FREE_POOL_SRCS),
                                "error": str(e)[:80]})
    finally:
        _REFRESH_BUSY[0] = False

def _pool_train_once():
    """Checker wave: re-verify the least-recently-proven exits against the
    real H5 search flow, re-admit good ones and bench failed ones. Drops
    exits that stay stale for over 10 min while the bench has room."""
    if _TRAIN_BUSY[0]:
        return
    _TRAIN_BUSY[0] = True
    try:
        now = time.time()
        with _FREE_POOL_LOCK:
            bad = {u for u, t in _POOL_BAD.items() if t > now}
            members = [u for u in _H5_POOL[0] if u not in bad]
        if not members:
            return
        slice_n = max(12, min(32, (len(members) + 3) // 4))
        wave = sorted([u for u in members
                       if now - _POOL_LASTOK.get(u, 0.0) >= _POOL_VERIFY_GAP],
                      key=lambda u: _POOL_LASTOK.get(u, 0.0))[:slice_n]
        if not wave:
            return
        ex = ThreadPoolExecutor(max_workers=min(_POOL_CONC, len(wave)))
        futs = {ex.submit(_h5_probe, u, 3): u for u in wave}
        cok = cbad = 0
        try:
            for f in futs:
                try:
                    res = f.result(timeout=8)
                except Exception:
                    res = None
                u = futs[f]
                if res:
                    _pool_mark_good(res[0], res[2])
                    cok += 1
                else:
                    _pool_mark_bad(u, "dead")
                    cbad += 1
        finally:
            ex.shutdown(wait=False)
        # Prune stale members only while the bench stays large enough.
        t2 = time.time()
        with _FREE_POOL_LOCK:
            if len(_FREE_POOL[0]) > 12:
                keep = [u for u in _FREE_POOL[0]
                        if u in _POOL_BAD and _POOL_BAD.get(u, 0.0) > t2
                        or t2 - _POOL_LASTOK.get(u, 0.0) <= 600]
                if keep:
                    _FREE_POOL[0] = keep[:_POOL_BENCH_MAX]
            _H5_POOL[0] = [u for u in _H5_POOL[0] if u in _FREE_POOL[0]]
            info = {"t": time.strftime("%H:%M:%S"), "wave": len(wave),
                    "ok": cok, "bad": cbad, "bench": len(_H5_POOL[0])}
        _POOL_CHECK_INFO.clear()
        _POOL_CHECK_INFO.update(info)
    finally:
        _TRAIN_BUSY[0] = False

def _pool_train_loop():
    """Checker daemon: one small verification wave every 15 s."""
    while True:
        try:
            if _FREE_POOL_ON[0] and _pool_all() and not _REFRESH_BUSY[0]:
                _pool_train_once()
        except Exception:
            pass
        time.sleep(_POOL_TRAIN_MS / 1000.0)

def _free_pool_loop():
    while True:
        try:
            _free_pool_refresh()
        except Exception:
            pass
        time.sleep(15)
# Scrape.do egress fallback (v1.6.5): platform calls go DIRECT first; on the
# IP-flag signature (HTTP 403/406) the endpoint family is re-routed through
# Scrape.do's rotating residential exits for 30 minutes, after which direct
# is probed again — so we automatically return to free egress once the
# platform's flag on our own IP decays. Scrape.do charges per *successful*
# request (free tier: 1000/month), therefore:
#   - tab-operating (bootstrap) is NEVER routed through it: it works direct
#     and its auth token arrives in a response header scrape.do drops;
#   - prewarm batches are skipped while the search family rides scrape.do.
# Verified: platform search rejects datacenter IPs (406) but accepts
# scrape.do residential exits (code:0), with customHeaders=true forwarding
# every signed header + POST body.
_SCRAPEDO_TOKEN = os.environ.get("SCRAPEDO_TOKEN", "").strip()
_SD_TTL = 1800.0
_SD_FALLBACK = {}                     # endpoint family -> until-ts
_SD_LOCK = threading.Lock()
_SD_CREDITS = [None]                  # last seen "scrape-do-remaining-credits"

def _sd_family(path):
    seg = path.split("?")[0].strip("/").split("/")
    return "/" + "/".join(seg[:3]) if len(seg) >= 3 else "/" + "/".join(seg)

def _sd_forced(path):
    # v1.6.8: the family flag now routes through the proxy pool too (free
    # pool first, scrape.do only if no pool), so it no longer requires
    # SCRAPEDO_TOKEN to be set.
    fam = _sd_family(path)
    with _SD_LOCK:
        until = _SD_FALLBACK.get(fam)
        if not until:
            return False
        if time.time() >= until:
            _SD_FALLBACK.pop(fam, None)
            return False
    return True

def _sd_mark(path):
    with _SD_LOCK:
        _SD_FALLBACK[_sd_family(path)] = time.time() + _SD_TTL

class _SDResp:
    """Shim so Scrape.do answers flow through the existing api_call logic."""
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self.headers = {}
        self._payload = payload
    def json(self):
        if self._payload is None:
            raise ValueError("scrape.do: non-json response")
        return self._payload

def _sd_fetch(method, url, headers, body, timeout=45):
    """One platform call via Scrape.do (rotating residential egress)."""
    r = requests.request(method, "https://api.scrape.do/",
                         params={"token": _SCRAPEDO_TOKEN, "url": url,
                                 "customHeaders": "true"},
                         headers=headers,
                         data=body.encode() if body else None,
                         timeout=timeout)
    if r.status_code == 200:
        try:                          # free credit telemetry from response header
            _SD_CREDITS[0] = int(r.headers.get("scrape-do-remaining-credits"))
        except (TypeError, ValueError):
            pass
        try:
            return _SDResp(200, r.json())
        except Exception:
            return _SDResp(502, None)
    return _SDResp(r.status_code, None)

UA_APP = ("com.community.oneroom/50020042 (Linux; U; Android 13; en_US; Redmi; "
          "Build/TQ2A.230405.003; Cronet/135.0.7012.3)")
SECRET_KEY = "76iRl07s0xSN9jqmEWAt79EBJZulIQIsV64FZr2O"
API_HOSTS = ["https://api6.aoneroom.com", "https://api5.aoneroom.com",
             "https://api4.aoneroom.com", "https://api3.aoneroom.com",
             "https://api4sg.aoneroom.com", "https://api6sg.aoneroom.com",
             "https://api.inprovider.com"]
CINEMETA = "https://v3-cinemeta.strem.io"
IMDB_SUGGEST = "https://v2.sg.media-imdb.com/suggestion"
SITES = {
    "netnaija": "https://netnaija.film",
    "moviebox": "https://movieboxonline.net",
}
HLS_SESSION_TTL = 6 * 3600      # CloudFront cookies last ~7 days; stay lower
START = time.time()

# --- playback config ------------------------------------------------------
# STREAM_PROXY=off (default): every stream card carries the original signed
# CDN URL, so video bytes never touch this server (zero bandwidth cost).
# STREAM_PROXY=on: cards point at /proxy/<token>, which forwards the byte
# stream (Range, 206, Content-Range, redirects) to the CDN with the source's
# headers. Use it only for CDNs that reject direct client access.
STREAM_PROXY = os.environ.get("STREAM_PROXY", "off").strip().lower()
STREAM_PROXY_ON = STREAM_PROXY in ("on", "1", "true", "yes")
# auto: proxy ONLY the CDNs that refuse a normal player request.
# bcdn.hakunaymatata.com answers 428 to every User-Agent but the app's and 429
# to any Referer, so a direct URL can never play in Stremio/Nuvio/VLC. Those
# files ride /proxy, which sends the app UA itself. STREAM_PROXY=off restores
# plain direct URLs (only players that can send the app UA will play them).
STREAM_PROXY_AUTO = STREAM_PROXY not in ("off", "0", "false", "no")
SOURCE_SITE = SITES["moviebox"]      # https://movieboxonline.net
# Request headers the source site itself sends to its CDN. Sent by /proxy and
# advertised through behaviorHints.proxyHeaders only when the CDN needs them.
CDN_HEADERS = {
    "Referer": SOURCE_SITE + "/",
    "Origin": SOURCE_SITE,
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36"),
}
# /proxy may only reach the source's own CDNs (it is not an open proxy).
_PROXY_HOSTS = ("aoneroom.com", "movieboxonline.net", "hakunaymatata.com",
                "cloudfront.net")

# --------------------------------------------------------------------------
# tiny per-entry TTL cache with definitive/transient distinction
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 2. utilities — TTL caches
# --------------------------------------------------------------------------
def _cache_put(store, key, val, ttl):
    store[key] = (val, time.time() + ttl)

def _cache_get(store, key):
    ent = store.get(key)
    if not ent:
        return False, None
    val, exp = ent
    if time.time() > exp:
        store.pop(key, None)
        return False, None
    return True, val

# --------------------------------------------------------------------------
# platform crypto (oneroom request signing)
# --------------------------------------------------------------------------

def _b64d(v):
    """CloudFront policies arrive URL-safe base64 ('_'/'-'); platform secrets
    are standard base64 — urlsafe_b64decode handles both."""
    return base64.urlsafe_b64decode(v + "=" * ((4 - len(v) % 4) % 4))

def _x_client_token(ts):
    return "%d,%s" % (ts, hashlib.md5(str(ts)[::-1].encode()).hexdigest())

def _sorted_query(url):
    p = urlparse(url)
    qs = parse_qs(p.query, keep_blank_values=True)
    if not qs:
        return ""
    return "&".join("%s=%s" % (k, v) for k in sorted(qs) for v in qs[k])

def _x_tr_signature(method, url, body, ts):
    p = urlparse(url)
    q = _sorted_query(url)
    cu = "%s?%s" % (p.path, q) if q else p.path
    bh = hashlib.md5(body.encode()).hexdigest() if body is not None else ""
    bl = str(len(body)) if body is not None else ""
    canon = "\n".join([method.upper(), "application/json", "application/json",
                       bl, str(ts), bh, cu])
    sig = base64.b64encode(
        hmac.new(_b64d(SECRET_KEY), canon.encode(), hashlib.md5).digest()
    ).decode()
    return "%d|2|%s" % (ts, sig)

def _client_info():
    return json.dumps({
        "package_name": "com.community.oneroom",
        "version_name": "3.0.03.0529.03",
        "version_code": 50020042,
        "os": "android", "os_version": "13",
        "install_ch": "ps",
        "device_id": "".join(random.choice("0123456789abcdef") for _ in range(32)),
        "install_store": "ps",
        "gaid": str(uuid.uuid4()),
        "brand": "Redmi", "model": "23078RKD5C",
        "system_language": "en", "net": "NETWORK_WIFI",
        "region": "US", "timezone": "Asia/Kolkata",
        "sp_code": "40401", "X-Play-Mode": "2",
    })

# --------------------------------------------------------------------------
# 3. platform api — token bootstrap, signed api_call, search
# --------------------------------------------------------------------------
_AUTH_TOKEN = None
_AUTH_LOCK = threading.RLock()
_AUTH_REAUTH_TS = 0.0          # last forced re-auth (throttle: 1 per 30s)

# platform circuit breaker: the API aggressively flags IPs by volume
# (403 "Service not available" -> 401 AUTH_FAIL cascades). When calls keep
# failing we go QUIET for 5 minutes so the flag decays; hammering makes
# every endpoint fail harder, including token issuance.
_PLAT_FAILS = 0
_PLAT_CB_UNTIL = 0.0
_PLAT_LOCK = threading.Lock()
# last failed platform call — surfaces in /health and /debug/stream so a
# deployed (blocked-IP) instance can be diagnosed without server logs.
_PLAT_LAST = {}

def _plt_record(status, host, path):
    try:
        _PLAT_LAST.clear()
        _PLAT_LAST.update({"t": time.strftime("%H:%M:%S"), "status": status,
                           "host": (host or "").split("//")[-1].split("/")[0],
                           "path": (path or "")[:70]})
    except Exception:
        pass

def _plat_ok():
    return time.time() >= _PLAT_CB_UNTIL

def _note_plat(ok):
    global _PLAT_FAILS, _PLAT_CB_UNTIL
    with _PLAT_LOCK:
        if ok:
            _PLAT_FAILS = 0
            return
        _PLAT_FAILS += 1
        if _PLAT_FAILS >= 4:
            _PLAT_CB_UNTIL = time.time() + 300   # 5 min of silence
            _PLAT_FAILS = 0
_AUTH_ERR_RE = re.compile(r"token|auth|login|expire|sign", re.I)

def _force_reauth():
    """Drop a server-side-expired token and pull a fresh one (throttled)."""
    global _AUTH_REAUTH_TS, _AUTH_TOKEN
    with _AUTH_LOCK:
        now = time.time()
        if now - _AUTH_REAUTH_TS < 30:
            return False
        _AUTH_REAUTH_TS = now
        _AUTH_TOKEN = None
        _bootstrap_token()
        return bool(_AUTH_TOKEN)

def _absorb_token(resp):
    global _AUTH_TOKEN
    xu = resp.headers.get("x-user", "")
    if not xu:
        return
    try:
        tok = json.loads(xu).get("token")
        if tok:
            with _AUTH_LOCK:
                _AUTH_TOKEN = tok
    except Exception:
        pass

def _bootstrap_token():
    """Anonymous auth token via tab-operating (x-user response header)."""
    if not _plat_ok():
        return
    if _FREE_POOL_ON[0] and not _pool_all():
        # Cold start: build the pool in the BACKGROUND and wait only a few
        # seconds for the first exits. A full synchronous build probes ~150
        # proxies and would block the player's request past its timeout.
        threading.Thread(target=_free_pool_refresh, daemon=True).start()
        t_wait = time.time() + 6
        while time.time() < t_wait and not _pool_all():
            time.sleep(0.25)
    try:
        # direct first; if no direct attempt yields a token, rotate pool
        # exits (up to 4 picks — free proxies are often dead). On an
        # IP-flagged host the pool is what actually yields the token.
        attempts = ([("direct", b) for b in API_HOSTS[:2]] +
                    ([("pool", None)] * 4 if _pool_all() else []))
        for kind, pbase in attempts:
            url = (pbase or API_HOSTS[0]) + "/wefeed-mobile-bff/tab-operating?page=1&tabId=0&version="
            ts = int(time.time() * 1000)
            headers = {
                "User-Agent": UA_APP,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Client-Token": _x_client_token(ts),
                "x-tr-signature": _x_tr_signature("GET", url, None, ts),
                "X-Client-Info": _client_info(),
                "X-Client-Status": "0",
                "X-M-Version": "11.7.0",
            }
            try:
                if kind == "pool":
                    r = requests.get(url, headers=headers, timeout=6,
                                     proxies=_pool_pick())
                else:
                    _POOL_TLS.url = None
                    kw = {"proxies": _PLAT_PROXIES} if _PLAT_PROXIES else {}
                    r = requests.get(url, headers=headers, timeout=10, **kw)
            except requests.RequestException:
                if kind == "pool":
                    _pool_note("dead")
                continue
            _absorb_token(r)
            if r.status_code < 400:
                if kind == "pool":
                    _pool_note("good")
                # A proxy may strip the x-user response header, so a 200
                # without a token is NOT success: keep trying the next exit
                # and the direct hosts, otherwise every later call 401s.
                if _AUTH_TOKEN:
                    return
                continue
            if kind == "pool" and r.status_code in (403, 406):
                _pool_note("block")
    except Exception:
        pass

def api_call(method, path, body=None, timeout=10):
    """Signed platform call with host rotation + 1 retry. Returns dict|None.
    None => transient failure (never cached by callers)."""
    global _AUTH_TOKEN
    if not _plat_ok():
        return None                    # circuit breaker: stay quiet, let the IP cool
    if not _AUTH_TOKEN and not path.startswith("/wefeed-mobile-bff/tab-operating"):
        with _AUTH_LOCK:
            if not _AUTH_TOKEN:
                _bootstrap_token()
    last = None
    t_api0 = time.time()          # whole-call budget (the player times out)
    # v1.6.8 fallback-only egress: calls go DIRECT first. On the IP-flag
    # signature (403/406) the endpoint family is re-routed through the
    # rotating proxy pool (env MOVIEBOX_PROXY_LIST + the auto-refreshed
    # free pool) when available, else scrape.do, for 30 minutes — after
    # which direct is probed again. tab-operating always stays direct
    # (its auth token arrives in a response header proxies must not touch).
    fb = None
    if _sd_forced(path):
        fb = "pool" if _pool_all() else ("sd" if _SCRAPEDO_TOKEN else None)
    rode_pool = False          # circuit breaker must not trip on proxy fails
    # v1.7.6 egress plan: ONE attempt per transport, best first. Pool exits die
    # constantly, so a pool call tries 3 different exits, then scrape.do (when
    # a token is set), then direct. A datacenter IP gets 403 in about a second,
    # so that last try is cheap. Before this, pool mode walked every API host
    # twice (14 dead exits, ~25s per call) and the player gave up before the
    # cards arrived, which is why a deploy showed no streams.
    plan = []
    if fb == "sd":
        plan = [("sd", API_HOSTS[0])]
    elif fb == "pool":
        plan = [("pool", API_HOSTS[0])] * 2
        if _SCRAPEDO_TOKEN:
            plan.append(("sd", API_HOSTS[0]))
        plan.append(("direct", API_HOSTS[0]))
    else:
        plan = [("direct", b) for b in API_HOSTS] * 2
    for mode, base in plan:
            if time.time() - t_api0 > 9:
                break             # player budget: stop starting new attempts
            url = base + path
            ts = int(time.time() * 1000)
            headers = {
                "User-Agent": UA_APP,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Client-Token": _x_client_token(ts),
                "x-tr-signature": _x_tr_signature(method, url, body, ts),
                "X-Client-Info": _client_info(),
                "X-Client-Status": "0",
                "X-M-Version": "11.7.0",
                "X-Forwarded-For": "103.241.224.%d" % random.randint(1, 254),
            }
            if _AUTH_TOKEN:
                headers["Authorization"] = "Bearer " + _AUTH_TOKEN
            try:
                if mode == "sd":
                    _POOL_TLS.url = None
                    r = _sd_fetch(method, url, headers, body)
                elif mode == "pool":
                    rode_pool = True
                    r = requests.request(method, url, headers=headers,
                                         data=body.encode() if body else None,
                                         timeout=min(timeout, 6), proxies=_pool_pick())
                else:
                    _POOL_TLS.url = None
                    kw = {"proxies": _PLAT_PROXIES} if _PLAT_PROXIES else {}
                    r = requests.request(method, url, headers=headers,
                                         data=body.encode() if body else None,
                                         timeout=timeout, **kw)
                    _absorb_token(r)
                    if (r.status_code in (403, 406) and fb is None
                            and not path.startswith("/wefeed-mobile-bff/tab-operating")):
                        # IP-flag signature on our direct egress: route this
                        # endpoint family through the fallback for 30 min and
                        # retry the call immediately — free pool preferred,
                        # scrape.do when no pool is available.
                        if _pool_all():
                            fb = "pool"
                        elif _SCRAPEDO_TOKEN:
                            fb = "sd"
                        if fb:
                            _sd_mark(path)
                            if fb == "pool":
                                rode_pool = True
                                r = requests.request(
                                    method, url, headers=headers,
                                    data=body.encode() if body else None,
                                    timeout=min(timeout, 6), proxies=_pool_pick())
                            else:
                                r = _sd_fetch(method, url, headers, body)
                if r.status_code in (403, 406, 429, 500, 502, 503, 504):
                    last = "http%d" % r.status_code
                    _plt_record(last, base, path)
                    if mode == "pool" and r.status_code in (403, 406):
                        _pool_note("block")   # this exit is platform-blocked
                    if mode == "sd":
                        break   # scrape.do transport trouble: host rotation gains nothing
                    continue    # next attempt: fresh exit / next host
                try:
                    d = r.json()
                except Exception:
                    _note_plat(False)
                    return None  # transient garbage
                if d.get("code") == 0:
                    _pool_note("good")       # sticky: keep riding this exit
                    _note_plat(True)
                    return d.get("data") or {}
                msg = str(d.get("message") or d.get("reason") or "api")
                # server-side token expiry ("Token is invalid") self-heals:
                # drop the stale token, bootstrap a fresh one, retry
                if _AUTH_TOKEN and _AUTH_ERR_RE.search(msg) and _force_reauth():
                    continue          # same call again, now with a fresh token
                # definitive API-level error (bad id, not found, ...) — the
                # service answered, so this is not an IP-health problem
                _pool_note("good")     # transport itself proved healthy
                return {"__error__": msg}
            except requests.RequestException as e:
                last = type(e).__name__
                _plt_record(last, base, path)
                if mode == "pool":
                    _pool_note("dead")       # bench this exit for 10 min
                if mode == "sd":
                    break
                continue    # next attempt: fresh exit / next host
    if not rode_pool:
        _note_plat(False)    # circuit breaker: only direct-egress failures count
    return None

# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# platform: search / dubs / play-info
# --------------------------------------------------------------------------

def search_subjects(kw, subject_type):
    """subject_type: 1=movie 2=series. Returns list of subject dicts.
    Filters results to the EXACT requested type (platform search sometimes
    mixes in EPG junk like 'Episode #1.347' of the other type). Fallback
    chain for the platform's flaky multi-word index: v2 -> v1 -> single
    longest word via v1."""
    def _filtered(subs):
        return [s for s in subs if int(s.get("subjectType") or 0) == subject_type]

    t0 = time.time()

    def _budget_left():
        # Search is the first stage of the player's request: keep the whole
        # strategy chain inside 8s, or the player gets nothing to show.
        return 8.0 - (time.time() - t0)

    def _v2(keyword):
        d = api_call("POST", "/wefeed-mobile-bff/subject-api/search/v2",
                     json.dumps({"keyword": keyword, "page": 1, "perPage": 20,
                                 "subjectType": subject_type, "tabId": "All"}),
                     timeout=6)
        if d is None:
            return None                     # transient (transport) failure
        if "__error__" in d:
            return []                       # platform answered: not found
        res = d.get("results") or []
        return _filtered(res[0].get("subjects", []) if res else [])

    def _v1(keyword):
        d = api_call("POST", "/wefeed-mobile-bff/subject-api/search",
                     json.dumps({"keyword": keyword, "page": 1, "perPage": 20,
                                 "subjectType": subject_type}),
                     timeout=6)
        if d is None:
            return None
        if "__error__" in d:
            return []
        return _filtered(d.get("items") or [])

    # v1.7.0: returns None when every strategy hit a transient transport
    # failure (callers must NOT cache that), [] only when the platform
    # definitively answered "no results".
    answered = False
    for strat in (lambda: _v2(kw), lambda: _v1(kw)):
        if _budget_left() <= 1.0:
            break
        subs = strat()
        if subs is None:
            continue          # flaky exit — next strategy rolls a fresh one
        answered = True
        if subs:
            return subs
    words = [w for w in re.split(r"\W+", kw) if len(w) > 1]
    if len(words) > 1 and _budget_left() > 1.0:
        w = max(words, key=len)
        for strat in (lambda: _v1(w), lambda: _v2(w)):
            if _budget_left() <= 1.0:
                break
            subs = strat()
            if subs is None:
                continue
            answered = True
            if subs:
                return subs
    return [] if answered else None

def subject_dubs(sid):
    d = api_call("GET", "/wefeed-mobile-bff/subject-api/get?subjectId=%s&update=0&status=0" % sid)
    if d is None:
        return None                     # transient — caller must not cache
    if "__error__" in d:
        return []
    return [x for x in (d.get("dubs") or []) if x.get("subjectId")]

def play_info(sid, se=None, ep=None):
    p = "/wefeed-mobile-bff/subject-api/play-info/v2?subjectId=%s&host=%s" % (sid, API_HOSTS[0])
    if se and ep:
        p += "&se=%s&ep=%s" % (se, ep)
    d = api_call("GET", p)
    if d is None or "__error__" in d:
        return None
    return d

# --------------------------------------------------------------------------
# title matching helpers
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 4. metadata — title matching + imdb/tmdb resolution
# --------------------------------------------------------------------------
_TAG = re.compile(r"\[(.*?)\]|\((.*?)\)")

def clean_title(t):
    t = _TAG.sub(" ", t or "")
    t = re.sub(r"\s+[Ss]\d{1,2}\s*-\s*[Ss]?\d{1,2}\s*$", "", t)  # S1-S4 ranges
    t = re.sub(r"\s+[Ss]\d{1,2}\s*$", "", t)                     # single S3
    t = re.sub(r"\s+[Ss]eason\s*\d{1,2}\s*$", "", t, flags=re.I)  # "Season 2"
    return re.sub(r"\s+", " ", t).strip()

def _year_of(s):
    m = re.match(r"(\d{4})", str(s or ""))
    return m.group(1) if m else ""

def _title_tokens(t):
    """Normalized token set for alias matching (×→x, punctuation stripped)."""
    t = clean_title(t or "").lower()
    t = t.replace("×", "x").replace("–", " ").replace("—", " ")
    t = re.sub(r"[^\w\s]", " ", t, flags=re.UNICODE)
    return set(w for w in t.split() if len(w) > 1)

def match_subjects(subjects, title, year, subject_type, season=None):
    """Return [(subject, lang_label)] matching cinemeta title/year.
    1) exact cleaned-title match; if none, 2) alias match: every token of the
    platform title (>=3 tokens) is contained in the imdb title — covers
    shortened platform names like "Demon Slayer the Movie: Mugen Train" for
    imdb's "Demon Slayer: Kimetsu no Yaiba - The Movie: Mugen Train".
    Year tolerance: ±1 for movies; if every candidate fails the year check
    but exactly ONE candidate exists, trust it (platform dates are often
    wrong)."""
    want = clean_title(title).lower()
    want_se = "%s s%d" % (want, season) if season else None
    want_stripped = re.sub(r"\s*part\s*\d+$", "", want)
    # v1.7.4: leading articles ("The/A/An") differ constantly between
    # sources (TMDB: "East Palace" vs the platform's "The East Palace") —
    # compare both raw and article-stripped forms.
    art = re.compile(r"^(the|a|an)\s+")
    want_art = art.sub("", want_stripped)
    exact, fuzzy = [], []
    want_toks = _title_tokens(title)
    want_art_toks = _title_tokens(art.sub("", title or ""))
    for s in subjects:
        if int(s.get("subjectType") or 0) != subject_type:
            continue
        st = clean_title(s.get("title") or "").lower()
        st_art = art.sub("", st)
        if (st == want or (want_se and st == want_se) or st == want_stripped
                or st_art == want_art or st == want_art or st_art == want_stripped):
            exact.append(s)
        elif exact == []:
            ctoks = _title_tokens(s.get("title"))
            ctoks_art = _title_tokens(art.sub("", s.get("title") or ""))
            if (len(want_toks) >= 4 and len(ctoks) >= 3 and ctoks <= want_toks):
                fuzzy.append((len(ctoks), ctoks, s))
            elif (ctoks_art and want_art_toks
                  and (ctoks_art == want_art_toks        # only the article differs
                       or (len(ctoks_art) >= 3 and ctoks_art <= want_art_toks))):
                # "the east palace" ({east,palace}) vs "east palace" ({east,palace})
                fuzzy.append((len(ctoks_art), ctoks_art, s))
    pool = exact or [s for _, _, s in
                     sorted(fuzzy, key=lambda x: -x[0])]
    if not pool:
        return []
    if subject_type == 1 and year:
        in_year = []
        for s in pool:
            sy = _year_of(s.get("releaseDate"))
            if not sy or abs(int(sy) - int(year)) <= 1:
                in_year.append(s)
        if in_year:
            pool = in_year
        elif len(pool) == 1:
            pass  # single exact-title match with odd upload year: trust it
        else:
            return []
    out = []
    for s in pool[:4]:
        label = (s.get("corner") or "").strip() or "Original"
        out.append((s, label))
    return out

# --------------------------------------------------------------------------
# Cinemeta + imdb resolution
# --------------------------------------------------------------------------

def cinemeta(ctype, imdb):
    hit, val = _cache_get(_CINEMETA_CACHE, (ctype, imdb))
    if hit:
        return val
    try:
        r = requests.get("%s/meta/%s/%s.json" % (CINEMETA, ctype, imdb), timeout=4)
        if r.status_code == 200:
            m = (r.json().get("meta") or {})
            name = m.get("name")
            if name:
                year = ""
                ri = str(m.get("releaseInfo") or "")
                mm = re.match(r"^(\d{4})", ri)
                if mm:
                    year = mm.group(1)
                val = {"name": name, "year": year,
                       "tmdb": str(m.get("moviedb_id") or "")}
                _cache_put(_CINEMETA_CACHE, (ctype, imdb), val, 12 * 3600)
                return val
        if r.status_code in (400, 404):
            _cache_put(_CINEMETA_CACHE, (ctype, imdb), None, 3600)
            return None
    except requests.RequestException:
        return None
    return None

def _imdb_suggest_id(imdb):
    """Keyless id→{name,year} via the IMDb suggestion API (accepts an id as
    query). Fallback when Cinemeta has no meta for an id."""
    hit, val = _cache_get(_IMDB_CACHE, ("byid", imdb))
    if hit:
        return val
    try:
        u = "%s/%s/%s.json" % (IMDB_SUGGEST, quote(imdb[:1]), quote(imdb))
        r = requests.get(u, timeout=4)
        if r.status_code == 200:
            for e in (r.json().get("d") or []):
                if e.get("id") == imdb and e.get("l"):
                    val = {"name": e.get("l"),
                           "year": str(e.get("y") or "")}
                    break
        _cache_put(_IMDB_CACHE, ("byid", imdb), val, 12 * 3600)
        return val
    except Exception:
        return None

def _imdb_suggest(title, year, ctype):
    try:
        u = "%s/%s/%s.json" % (IMDB_SUGGEST, quote(title.lower()[:1]), quote(title))
        r = requests.get(u, timeout=4)
        if r.status_code != 200:
            return None
        want = clean_title(title).lower()
        for e in r.json().get("d", []):
            if (e.get("l") or "").strip().lower() != want:
                continue
            y = str(e.get("y") or "")
            if year and y and abs(int(y) - int(year)) > 1:
                continue
            qid = e.get("qid") or ""
            if ctype == "movie" and qid not in ("movie", "video", "videoGame", ""):
                if qid in ("tvSeries", "tvMiniSeries"):
                    continue
            if ctype == "series" and qid not in ("tvSeries", "tvMiniSeries"):
                continue
            return e.get("id")
    except Exception:
        return None
    return None

def _tmdb_find(title, year, ctype):
    try:
        t = "movie" if ctype == "movie" else "tv"
        r = requests.get("https://api.themoviedb.org/3/search/%s" % t,
                         params={"api_key": TMDB_API_KEY, "query": title,
                                 "year": year if ctype == "movie" else None,
                                 "first_air_date_year": year if ctype == "series" else None},
                         timeout=10)
        if r.status_code != 200:
            return None
        res = (r.json().get("results") or [])
        if not res:
            return None
        want = clean_title(title).lower()
        for cand in res:
            nm = cand.get("title" if t == "movie" else "name") or ""
            if clean_title(nm).lower() != want:
                continue
            tid = cand.get("id")
            r2 = requests.get("https://api.themoviedb.org/3/%s/%d/external_ids" % (t, tid),
                              params={"api_key": TMDB_API_KEY}, timeout=10)
            if r2.status_code == 200:
                return r2.json().get("imdb_id")
    except Exception:
        return None
    return None

def _tmdb_find_id(ctype, imdb):
    """id -> {name, year, tmdb} via TMDB /find (external_source=imdb_id).
    Fastest of the three sources and returns the tmdb id we need for the
    alt-title rescue for free."""
    try:
        r = requests.get("https://api.themoviedb.org/3/find/%s" % imdb,
                         params={"api_key": TMDB_API_KEY,
                                 "external_source": "imdb_id"}, timeout=4)
        if r.status_code != 200:
            return None
        d = r.json()
        rec = ((d.get("movie_results") or [None])[0] if ctype == "movie"
               else (d.get("tv_results") or [None])[0])
        if not rec:
            return None
        name = rec.get("title") or rec.get("name")
        if not name:
            return None
        date = rec.get("release_date") or rec.get("first_air_date") or ""
        return {"name": name, "year": date[:4], "tmdb": str(rec.get("id") or "")}
    except Exception:
        return None

_META_EX = ThreadPoolExecutor(max_workers=6)

def _meta_any(ctype, imdb):
    """id -> {name, year, tmdb}: CINEMETA / TMDB / IMDb-suggest race in
    parallel, first valid answer wins (each is ~0.1-0.4s warm, but any of
    them can hit a slow spell — the old serial chain could block a cold
    stream build for 18s). Result cached 12h; a total loss caches nothing
    so the next request retries."""
    hit, val = _cache_get(_CINEMETA_CACHE, (ctype, imdb))
    if hit:
        return val
    futs = [_META_EX.submit(cinemeta, ctype, imdb),
            _META_EX.submit(_tmdb_find_id, ctype, imdb),
            _META_EX.submit(_imdb_suggest_id, imdb)]
    winner = None
    deadline = time.time() + 7
    while futs and not winner:
        wait(futs, timeout=max(0.2, deadline - time.time()),
             return_when=FIRST_COMPLETED)
        for f in list(futs):
            if not f.done():
                continue
            futs.remove(f)
            try:
                v = f.result()
            except Exception:
                v = None
            if v and v.get("name"):
                winner = v
                break
    if winner:
        winner.setdefault("tmdb", "")
        _cache_put(_CINEMETA_CACHE, (ctype, imdb), winner, 12 * 3600)
        return winner
    # definitive miss (cinemeta 404 caches None itself); otherwise transient
    hit2, val2 = _cache_get(_CINEMETA_CACHE, (ctype, imdb))
    return val2 if hit2 else None

def resolve_imdb(title, year, ctype):
    key = (title.lower(), year, ctype)
    hit, val = _cache_get(_IMDB_CACHE, key)
    if hit:
        return val
    val = _imdb_suggest(title, year, ctype) or _tmdb_find(title, year, ctype)
    if val:
        _cache_put(_IMDB_CACHE, key, val, 24 * 3600)
    else:
        _cache_put(_IMDB_CACHE, key, None, 4 * 3600)
    return val

_CINEMETA_CACHE = {}
_IMDB_CACHE = {}

# --------------------------------------------------------------------------
# 5. catalogs — REMOVED. The addon serves streams only, so it scrapes no
# shelves and answers no /catalog/ route. Title lookup for playback goes
# through the platform search API in section 3.
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# DASH -> HLS bridge
# --------------------------------------------------------------------------

_MPD_CACHE = {}     # dash_base -> {reps, audio, dur, seg_dur, exp}

# --------------------------------------------------------------------------
# 6. cdn / dash — CloudFront cookies, MPD parsing, DASH manifests
# --------------------------------------------------------------------------
def _cf_parts(sign_cookie):
    try:
        parts = {}
        for p in sign_cookie.rstrip(";").split(";"):
            if "=" in p:
                k, v = p.split("=", 1)
                parts[k.strip()] = v
        if not all(k in parts for k in ("CloudFront-Policy", "CloudFront-Signature",
                                        "CloudFront-Key-Pair-Id")):
            return None
        return parts
    except Exception:
        return None

def _dash_base(policy_value):
    try:
        pol = _b64d(policy_value).decode(errors="replace")
        m = re.search(r'Resource"?\s*:\s*"(https://[^"]+)/\*"', pol)
        return m.group(1) if m else None
    except Exception:
        return None

def _signed(base, fname, cf):
    return "%s/%s?%s" % (base, fname, urlencode(
        {"Policy": cf["CloudFront-Policy"],
         "Signature": cf["CloudFront-Signature"],
         "Key-Pair-Id": cf["CloudFront-Key-Pair-Id"]}))

def _parse_mpd(xml_text):
    """-> {video:[{id,height,bandwidth}], audio:[{id,lang,bandwidth}], dur, seg_dur}"""
    ns = {"m": "urn:mpeg:dash:schema:mpd:2011"}
    root = ET.fromstring(xml_text.encode() if isinstance(xml_text, str) else xml_text)
    def dur_to_s(s):
        if not s:
            return 0.0
        m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", s)
        if not m:
            return 0.0
        h, mi, se = m.groups()
        return int(h or 0) * 3600 + int(mi or 0) * 60 + float(se or 0)
    dur = dur_to_s(root.get("mediaPresentationDuration"))
    video, audio = [], []
    for aset in root.findall(".//m:AdaptationSet", ns):
        ct = aset.get("contentType") or ""
        for rep in aset.findall("m:Representation", ns):
            rid = rep.get("id")
            bw = int(rep.get("bandwidth") or 0)
            if ct == "video" or rep.get("height"):
                video.append({"id": rid, "height": int(rep.get("height") or 0),
                              "width": int(rep.get("width") or 0), "bw": bw,
                              "codecs": rep.get("codecs") or "hev1"})
            elif ct == "audio" or rep.get("audioSamplingRate"):
                audio.append({"id": rid, "lang": aset.get("lang") or "und", "bw": bw,
                              "codecs": rep.get("codecs") or "mp4a.40.2"})
    # per-kind expanded SegmentTimeline (real per-segment durations, seconds)
    tl = {}
    for aset in root.findall(".//m:AdaptationSet", ns):
        ct = aset.get("contentType") or ("audio" if aset.get("lang") else "video")
        if ct in tl:
            continue
        t = aset.find(".//m:SegmentTemplate", ns)
        if t is None:
            continue
        ts = float(t.get("timescale") or 1)
        stl = t.find("m:SegmentTimeline", ns)
        if stl is None:
            continue
        durs = []
        for s in stl.findall("m:S", ns):
            d = s.get("d")
            if not d:
                continue
            rep = int(s.get("r") or 0) + 1
            durs.extend([float(d) / ts] * rep)
        if durs:
            tl[ct] = durs
    seg_dur = 5.0
    if tl:
        k = "video" if "video" in tl else list(tl.keys())[0]
        seg_dur = sum(tl[k]) / len(tl[k])
    if not tl:
        tmpl = root.find(".//m:SegmentTemplate", ns)
        if tmpl is not None and tmpl.get("duration"):
            ts = float(tmpl.get("timescale") or 1)
            seg_dur = float(tmpl.get("duration")) / ts if ts else 5.0
    return {"video": video, "audio": audio, "dur": dur, "seg_dur": seg_dur or 5.0, "tl": tl}

def get_mpd_info(dash_base, cookie):
    hit, val = _cache_get(_MPD_CACHE, dash_base)
    if hit:
        return val
    try:
        r = requests.get(dash_base + "/index.mpd",
                         headers={"Cookie": cookie, "User-Agent": "ExoPlayerLib/2.18.7"},
                         timeout=15)
        if r.status_code == 200 and b"<MPD" in r.content[:600]:
            info = _parse_mpd(r.text)
            if info["video"]:
                _cache_put(_MPD_CACHE, dash_base, info, 30 * 60)
                return info
        if r.status_code in (400, 403, 404):
            _cache_put(_MPD_CACHE, dash_base, None, 15 * 60)
            return None
    except requests.RequestException:
        return None
    return None

_MPD_RAW_CACHE = {}   # dash_base -> raw MPD xml (30 min)

def get_mpd_raw(dash_base, cookie):
    hit, val = _cache_get(_MPD_RAW_CACHE, dash_base)
    if hit:
        return val
    try:
        r = requests.get(dash_base + "/index.mpd",
                         headers={"Cookie": cookie, "User-Agent": "ExoPlayerLib/2.18.7"},
                         timeout=15)
        if (r.status_code == 200 and b"<MPD" in r.content[:600]
                and len(r.content) < 1_500_000):        # egress guard: text only
            _cache_put(_MPD_RAW_CACHE, dash_base, r.text, 30 * 60)
            return r.text
    except requests.RequestException:
        pass
    return None

_S_ENTRY = re.compile(r"<S\s+([^>]*?)/?>")

def _trim_timeline_body(body, keep):
    """Trim an AdaptationSet's SegmentTimeline to its first `keep` segments."""
    m = re.search(r"<SegmentTimeline>(.*?)</SegmentTimeline>", body, re.S)
    if not m:
        return body
    out, count = [], 0
    for e in _S_ENTRY.findall(m.group(1)):
        if count >= keep:
            break
        dm = re.search(r'd="(\d+)"', e)
        if not dm:
            continue
        d = int(dm.group(1))
        rm = re.search(r'r="(\d+)"', e)
        rep = (int(rm.group(1)) + 1) if rm else 1
        tm = re.search(r't="(\d+)"', e)
        take = min(rep, keep - count)
        if take <= 0:
            break
        parts = []
        if tm:
            parts.append('t="%s"' % tm.group(1))
        parts.append('d="%d"' % d)
        if take > 1:
            parts.append('r="%d"' % (take - 1))
        out.append("<S %s />" % " ".join(parts))
        count += take
    return body[:m.start(1)] + "\n" + "\n".join(out) + "\n" + body[m.end(1):]

def dash_manifest(sid, se, ep):
    """Stateless rewritten DASH MPD for native players (Stremio/Nuvio):
    the platform's own manifest with (a) segment URLs made absolute and
    query-signed with the CloudFront cookie (players can't send Cookie
    headers), and (b) each AdaptationSet's SegmentTimeline trimmed to the
    segments that actually exist on the CDN. Text-only: a few KB."""
    pi = _cached_play(sid, se or None, ep or None)
    # The card is built from the first DASH candidate that carries a signed
    # cookie, and play-info usually lists a 23s decoy clip FIRST. Taking
    # streams[0] here picked the decoy, found no cookie and answered 404 —
    # the Bigg Boss card was there but could never play.
    streams = (pi or {}).get("streams") or []
    pl = next((c for c in streams if c.get("signCookie")), None)
    if pl is None and streams:
        pl = streams[0]
    ck = (pl or {}).get("signCookie") or ""
    if not ck:
        return None
    cf = _cf_parts(ck)
    dash = _dash_base(cf.get("CloudFront-Policy")) if cf else None
    if not dash:
        return None
    xml = get_mpd_raw(dash, ck)
    if not xml:
        return None
    info = _parse_mpd(xml)
    qs = urlencode({"Policy": cf["CloudFront-Policy"],
                    "Signature": cf["CloudFront-Signature"],
                    "Key-Pair-Id": cf["CloudFront-Key-Pair-Id"]})
    qs = qs.replace("&", "&amp;")   # XML attribute: raw & must be &amp;
    xml = xml.replace('initialization="init-stream$RepresentationID$.m4s"',
                      'initialization="%s/init-stream$RepresentationID$.m4s?%s"' % (dash, qs))
    xml = xml.replace('media="chunk-stream$RepresentationID$-$Number%05d$.m4s"',
                      'media="%s/chunk-stream$RepresentationID$-$Number%%05d$.m4s?%s"' % (dash, qs))
    out, pos, kind_durs = [], 0, {}
    for m in re.finditer(r"(<AdaptationSet\b[^>]*>)(.*?)(</AdaptationSet>)", xml, re.S):
        head, body = m.group(1), m.group(2)
        kind = "audio" if 'contentType="audio"' in head or 'lang="' in head else "video"
        tl = (info.get("tl") or {}).get(kind)
        reps = info.get(kind) or []
        if tl and reps:
            last = min(_last_good_seg(dash, r["id"], len(tl), cf) for r in reps)
            body = _trim_timeline_body(body, last)
            kind_durs[kind] = sum(tl[:last])
        out.append(xml[pos:m.start()])
        out.append(head + body + m.group(3))
        pos = m.end()
    out.append(xml[pos:])
    xml = "".join(out)
    if kind_durs:
        total = min(kind_durs.values())
        xml = re.sub(r'mediaPresentationDuration="[^"]+"',
                     'mediaPresentationDuration="PT%.3fS"' % total, xml, count=1)
        xml = re.sub(r'maxSegmentDuration="[^"]+"', 'maxSegmentDuration="PT6.5S"', xml, count=1)
    return xml


# --------------------------------------------------------------------------
# 7. hls — stateless playlists from the MPD timeline
# --------------------------------------------------------------------------
def hls_master(sess, subs=()):
    """Master playlist. `subs` = raw language codes — emitted as a proper
    EXT-X-MEDIA TYPE=SUBTITLES group so manifest-driven players (Nuvio,
    tvOS, ExoPlayer) see the subtitle tracks inside the HLS itself."""
    mpd = sess["mpd"]
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
    auds = mpd["audio"]
    if auds:
        for i, a in enumerate(auds):
            lines.append("#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"aud\",NAME=\"%s\","
                         "DEFAULT=%s,AUTOSELECT=YES,LANGUAGE=\"%s\",URI=\"a%d.m3u8\""
                         % (a["lang"].upper(), "YES" if i == 0 else "NO", a["lang"], i))
    subs = list(dict.fromkeys(s for s in subs if s))
    if subs:
        for lan in subs:
            lg, nm = _lang_hls(lan)
            lines.append("#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID=\"subs\",NAME=\"%s\","
                         "DEFAULT=NO,AUTOSELECT=YES,LANGUAGE=\"%s\",URI=\"sub-%s.m3u8\""
                         % (nm, lg, lan))
    for v in mpd["video"]:
        # hev1 -> hvc1: identical HEVC bitstream tag, but hvc1 is what
        # Safari/iOS/AVPlayer and strict hls.js builds accept; players that
        # don't care ignore the difference.
        vcodecs = v["codecs"].replace("hev1", "hvc1")
        codecs = vcodecs + ("," + ",".join(a["codecs"] for a in auds) if auds else "")
        res = "%dx%d" % (v["width"], v["height"]) if v.get("width") else str(v["height"])
        extra = ("AUDIO=\"aud\"" if auds else "") + (",SUBTITLES=\"subs\"" if subs else "")
        lines.append("#EXT-X-STREAM-INF:BANDWIDTH=%d,RESOLUTION=%s,CODECS=\"%s\"%s"
                     % (v["bw"], res, codecs, ("," + extra) if extra else ""))
        lines.append("v%s.m3u8" % v["id"])
    return "\n".join(lines) + "\n"

def hls_sub_playlist(sid, se, ep, lan):
    """Single-segment subtitle media playlist wrapping the WebVTT — the
    HLS-spec way to attach subs (players resolve /sub/... against our host)."""
    pi = _cached_play(sid, se or None, ep or None)
    pl = (pi.get("streams") or [None])[0] if pi else None
    if not pl or not pl.get("id"):
        return None
    caps = fetch_captions(sid, pl["id"])
    if not any(c.get("lan") == lan for c in caps):
        return None
    try:
        dur = float(pl.get("duration") or 3600)
    except (TypeError, ValueError):
        dur = 3600.0
    lines = ["#EXTM3U", "#EXT-X-VERSION:3",
             "#EXT-X-TARGETDURATION:%d" % max(1, math.ceil(dur)),
             "#EXT-X-MEDIA-SEQUENCE:0",
             "#EXTINF:%.3f," % dur,
             "/sub/%s/%d/%d/%s.vtt" % (sid, se, ep, lan),
             "#EXT-X-ENDLIST"]
    return "\n".join(lines) + "\n"

_TAIL_CACHE = {}   # (dash, rep) -> last segment index that exists on the CDN

def _seg_exists(dash, rep, i, cf):
    try:
        r = requests.get(_signed(dash, "chunk-stream%s-%05d.m4s" % (rep, i), cf),
                         headers={"Range": "bytes=0-1"}, timeout=8)
        return r.status_code in (200, 206)
    except Exception:
        return False

def _last_good_seg(dash, rep, n, cf):
    """Some platform uploads have an MPD duration inflated ~1.2x — the
    playlist lists segments that don't exist on the CDN, so players die
    ~83% into the episode with a load error. Probe the tail once (cheap:
    heuristic point first, then binary search) and trim the playlist to
    what actually exists, ending it cleanly with ENDLIST."""
    key = (dash, rep)
    hit, val = _cache_get(_TAIL_CACHE, key)
    if hit:
        return val
    last = n
    if n > 1 and not _seg_exists(dash, rep, n, cf):
        # common pattern: exactly ~83.25% of the listed count exists
        k = max(1, int(n * 0.8325))
        if _seg_exists(dash, rep, k, cf) and not _seg_exists(dash, rep, k + 1, cf):
            last = k
        else:
            lo, hi = 1, n - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if _seg_exists(dash, rep, mid, cf):
                    lo = mid
                else:
                    hi = mid - 1
            last = lo
        if last < 2:      # probe looked broken — serve the full list
            last = n
    _cache_put(_TAIL_CACHE, key, last, 1800)
    return last

def hls_media(sess, rep_id, kind):
    mpd = sess["mpd"]
    tl = (mpd.get("tl") or {}).get("video" if kind == "v" else "audio")
    if tl:
        durs, n = tl, len(tl)
        tgt = int(math.ceil(max(durs)))
    else:
        seg = mpd["seg_dur"] or 5.0
        durs, n = None, max(1, int(math.ceil((mpd["dur"] or 0) / seg)))
        tgt = int(math.ceil(seg))
    n = _last_good_seg(sess["dash"], rep_id, n, sess["cf"])
    use = durs[:n] if durs else None
    if use:
        tgt = int(math.ceil(max(use)))
    lines = ["#EXTM3U", "#EXT-X-VERSION:7",
             "#EXT-X-TARGETDURATION:%d" % tgt,
             "#EXT-X-PLAYLIST-TYPE:VOD",
             "#EXT-X-MAP:URI=\"%s\"" % _signed(sess["dash"], "init-stream%s.m4s" % rep_id, sess["cf"])]
    for i in range(1, n + 1):
        d = use[i - 1] if use else (mpd["seg_dur"] or 5.0)
        lines.append("#EXTINF:%.3f," % d)
        lines.append(_signed(sess["dash"], "chunk-stream%s-%05d.m4s" % (rep_id, i), sess["cf"]))
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"

# --------------------------------------------------------------------------
# stream handler
# --------------------------------------------------------------------------

def _res_label(heights):
    hs = sorted(set(heights), reverse=True)
    if not hs:
        return "HD"
    return "MULTI" if len(hs) > 1 else str(hs[0])

_PHASE = {}              # last build: stage -> ms (shown by /debug/stream)
_STREAM_CACHE = {}       # (ctype, imdb, se, ep) -> (card list, expiry)
_STREAM_CACHE_TTL = 10800  # 3h: a prewarmed next-episode outlives the current one
_STREAM_STALE = {}        # key -> (expiry, streams): served instantly while a
                          # background rebuild refreshes the fresh cache
_STREAM_STALE_TTL = 24 * 3600
_STREAM_REFRESHING = set()
_REFRESH_LOCK = threading.Lock()
_PLAY_CACHE = {}         # (sid, se, ep) -> play-info payload (10 min)
_DUB_CACHE = {}          # sid -> dub list (30 min)
_SEARCH_CACHE = {}       # (kw, subject_type) -> subjects (10 min)

def _cached_search(kw, subject_type):
    key = (kw, subject_type)
    hit, val = _cache_get(_SEARCH_CACHE, key)
    if hit:
        return val
    val = search_subjects(kw, subject_type)
    # v1.7.0: None = transient transport failure — NEVER cached (the next
    # request retries). [] = the platform definitively answered "not in
    # catalog" — safe to cache for the full TTL.
    if val is None:
        return None
    _cache_put(_SEARCH_CACHE, key, val, 600)
    return val

def _cached_dubs(sid):
    hit, val = _cache_get(_DUB_CACHE, sid)
    if hit:
        return val
    val = subject_dubs(sid)
    if val is None:
        return None
    _cache_put(_DUB_CACHE, sid, val, 1800)
    return val

def _cached_play(sid, se, ep):
    key = (str(sid), se, ep)
    hit, val = _cache_get(_PLAY_CACHE, key)
    if hit:
        # Signed CDN URLs expire: a cached answer with a dead signature is
        # thrown away so playback always resolves a fresh URL.
        streams = (val or {}).get("streams") or []
        if not any(url_expired((s or {}).get("url") or "") for s in streams):
            return val
    val = play_info(sid, se, ep)
    if val is None:
        return None
    _cache_put(_PLAY_CACHE, key, val, 3600)
    return val

# --------------------------------------------------------------------------
# web API (netnaija.film / h5api-bff): subtitles
# The site's play endpoint is IP-gated against servers, but its caption
# endpoint is not — it serves signed subtitle URLs (~7-day CloudFront
# wildcard policy on cacdn.hakunaymatata.com/subtitle/*) for every dub.
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# 8. subtitles — caption endpoints, SRT->VTT
# --------------------------------------------------------------------------
_WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_WEB_JWT = None
_WEB_JWT_TS = 0.0
_SUB_CACHE = {}   # (sid, stream_id) -> captions list (1h)
_VTT_CACHE = {}   # (sid, se, ep, lan) -> vtt body (6h)
_LANG3 = {"ar": "ara", "en": "eng", "es": "spa", "fil": "fil", "fr": "fra",
          "in_id": "ind", "id": "ind", "ms": "msa", "pt": "por", "ru": "rus",
          "bn": "ben", "hi": "hin", "ur": "urd", "pa": "pan", "zh": "zho",
          "ko": "kor", "ja": "jpn", "th": "tha", "vi": "vie", "tr": "tur",
          "de": "deu", "ita": "ita", "it": "ita"}

_LANG_NAME = {"ar": "Arabic", "bn": "Bangla", "en": "English", "es": "Spanish",
              "fil": "Filipino", "fr": "French", "in_id": "Indonesian", "id": "Indonesian",
              "ms": "Malay", "pt": "Portuguese", "ru": "Russian", "hi": "Hindi",
              "ur": "Urdu", "pa": "Punjabi", "zh": "Chinese", "ko": "Korean",
              "ja": "Japanese", "th": "Thai", "vi": "Vietnamese", "tr": "Turkish",
              "de": "German", "it": "Italian"}

def _lang_hls(code):
    """(LANGUAGE attr, display NAME) for HLS subtitle renditions."""
    return ({"in_id": "id"}.get(code, code), _LANG_NAME.get(code, code))

def _web_jwt():
    """Anonymous web JWT via the site's search-suggest (x-user response
    header). Ungated — works from datacenter IPs, unlike subject/play."""
    global _WEB_JWT, _WEB_JWT_TS
    if _WEB_JWT and time.time() - _WEB_JWT_TS < 6 * 3600:
        return _WEB_JWT
    try:
        r = requests.post("https://netnaija.film/wefeed-h5api-bff/subject/search-suggest",
                          json={"keyword": "a", "perPage": 1},
                          headers={"Accept": "application/json",
                                   "Content-Type": "application/json",
                                   "X-Client-Info": json.dumps({"timezone": "Asia/Dhaka"}),
                                   "X-Request-Lang": "en", "User-Agent": _WEB_UA,
                                   "Origin": "https://netnaija.film",
                                   "Referer": "https://netnaija.film/"},
                          timeout=8)
        xu = r.headers.get("x-user") or ""
        if xu:
            try:
                tok = json.loads(xu).get("token") or ""
                if tok:
                    _WEB_JWT, _WEB_JWT_TS = tok, time.time()
            except Exception:
                pass
    except Exception:
        pass
    return _WEB_JWT

def fetch_captions(sid, stream_id):
    """Subtitle tracks for one stream. Primary: the platform's own mobile
    caption endpoint (get-stream-captions — same signed API as play-info,
    discovered in phisher98's CloudStream MovieBoxProvider). Fallback: the
    site's web caption endpoint (netnaija.film h5api-bff; ungated).
    Returns [{id, lan, lanName, url}, ...]; empty on failure."""
    if not stream_id:
        return []
    key = (str(sid), str(stream_id))
    hit, val = _cache_get(_SUB_CACHE, key)
    if hit:
        return val
    def _mobile():
        d = api_call("GET", "/wefeed-mobile-bff/subject-api/get-stream-captions"
                     "?subjectId=%s&streamId=%s" % (sid, stream_id))
        return (d.get("extCaptions") or []) if (d and "__error__" not in d) else []
    caps = _mobile()
    if len(caps) < 2:            # flaky endpoint — one quick retry
        time.sleep(0.4)
        retry = _mobile()
        if len(retry) > len(caps):
            caps = retry
    if len(caps) < 2:            # still thin — try the web endpoint, keep the longer list
        web = _web_captions(sid, stream_id)
        if len(web) > len(caps):
            caps = web
    _cache_put(_SUB_CACHE, key, caps, 3600 if caps else 180)
    return caps

def _web_captions(sid, stream_id):
    """Fallback: the netnaija.film web caption endpoint (needs a web JWT)."""
    for attempt in (1, 2):
        tok = _web_jwt()
        if not tok:
            return []
        try:
            r = requests.get("https://netnaija.film/wefeed-h5api-bff/subject/caption"
                             "?format=HLS&id=%s&subjectId=%s" % (stream_id, sid),
                             headers={"Accept": "application/json",
                                      "X-Client-Info": json.dumps({"timezone": "Asia/Dhaka"}),
                                      "X-Request-Lang": "en",
                                      "Authorization": "Bearer " + tok,
                                      "User-Agent": _WEB_UA,
                                      "Referer": "https://netnaija.film/"},
                             timeout=6)
        except requests.RequestException:
            return []
        if r.status_code in (401, 403):
            global _WEB_JWT_TS
            _WEB_JWT_TS = 0.0          # force a fresh token, retry once
            continue
        try:
            return ((r.json().get("data") or {}).get("captions")) or []
        except Exception:
            return []
    return []

def _srt_to_vtt(srt):
    """Minimal SRT -> WebVTT conversion (comma -> dot milliseconds, drop
    standalone cue numbers, WEBVTT header). Stremio's web player wants VTT."""
    s = (srt or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = s.split("\n")
    out, i, n = ["WEBVTT", "X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0", ""], 0, len(lines)
    while i < n:
        if lines[i].strip().isdigit() and i + 1 < n and "-->" in lines[i + 1]:
            i += 1
            continue
        out.append(lines[i])
        i += 1
    body = "\n".join(out).strip() + "\n"
    return re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", body)

def _lazy_sub(sid, se, ep, lan):
    """Stateless VTT subtitle for one (sid, se, ep, lan) — mirrors _lazy_hls."""
    key = (str(sid), se, ep, lan)
    hit, val = _cache_get(_VTT_CACHE, key)
    if hit:
        return val
    pi = _cached_play(sid, se or None, ep or None)
    pl = (pi.get("streams") or [None])[0] if pi else None
    if not pl or not pl.get("id"):
        return None
    caps = fetch_captions(sid, pl["id"])
    c = next((x for x in caps if x.get("lan") == lan), None)
    if not c or not c.get("url"):
        return None
    try:
        r = requests.get(c["url"], headers={"User-Agent": _WEB_UA}, timeout=10)
        if r.status_code != 200 or not r.text.strip() or len(r.text) > 2_500_000:
            return None                                          # egress guard
        vtt = _srt_to_vtt(r.text)
    except requests.RequestException:
        return None
    if len(_VTT_CACHE) > 240:
        _VTT_CACHE.clear()
    _cache_put(_VTT_CACHE, key, vtt, 6 * 3600)
    return vtt

# --------------------------------------------------------------------------
# 9. stream cards — per-dub cards, caching, pre-warm
# --------------------------------------------------------------------------
_CODEC_LABEL = {"hevc": "HEVC", "h265": "HEVC", "h264": "H.264", "avc": "H.264",
                "av1": "AV1"}
_SUB_DISP = {"in_id": "id"}          # nicer code shown in the card sub line

def _fmt_size(n):
    """Bytes -> human readable; blank for junk values."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    if n < 10 * 1024 * 1024:         # < 10 MB is not worth a card slot
        return ""
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024.0
        if n < 1024 or unit == "TB":
            return "%.1f %s" % (n, unit)
    return ""

def _fmt_dur(secs):
    try:
        secs = int(secs)
    except (TypeError, ValueError):
        return ""
    if secs < 60:
        return ""
    if secs >= 3600:
        return "%dh%02dm" % (secs // 3600, (secs % 3600) // 60)
    return "%d min" % (secs // 60)

def _res_range(pi, pl):
    """'480p-1080p' style label from play-info resolutions."""
    raw = pi.get("displayResolutions") or (pl or {}).get("resolutions") or ""
    try:
        heights = sorted({int(x) for x in re.findall(r"\d{3,4}", str(raw))})
    except Exception:
        heights = []
    if not heights:
        return "MULTI"
    if len(heights) == 1:
        return "%dp" % heights[0]
    return "%dp–%dp" % (heights[0], heights[-1])

def _sub_line(subs):
    """Third card line: subtitle count + languages."""
    if not subs:
        return "▣ NO SUB"
    codes = [_SUB_DISP.get(s["id"][4:], s["id"][4:]) for s in subs]
    more = " +%d" % (len(codes) - 3) if len(codes) > 3 else ""
    return "▣ %d SUB · %s%s" % (len(subs), ", ".join(codes[:3]), more)

_LABEL_PRETTY = {"esla": "Spanish", "ptbr": "Portuguese (BR)", "pt": "Portuguese",
                 "es": "Spanish", "id": "Indonesian"}

def _pretty_label(nm):
    nm = (nm or "").strip()
    return _LABEL_PRETTY.get(nm.lower(), nm) or "Dub"

def _res_from_pi(pi, pl):
    """Resolution label from play-info (no MPD fetch needed at card time)."""
    raw = pi.get("displayResolutions") or (pl or {}).get("resolutions") or ""
    try:
        heights = [int(x) for x in re.findall(r"\d{3,4}", str(raw))]
    except Exception:
        heights = []
    return _res_label(heights) if heights else "MULTI"

# --------------------------------------------------------------------------
# 9a. naming engine — MovieBox-style titles, languages, descriptions
#
# display_name / language_tag / canonical_language / language_rank /
# stem_title / extract_quality / extract_source_type / build_description
# (camelCase aliases at the end of this block).
# Every value comes from the source payload: nothing is invented.
# --------------------------------------------------------------------------
_LANG_ALIASES = {
    "hindi": "Hindi", "hin": "Hindi", "hi": "Hindi",
    "english": "English", "eng": "English", "en": "English",
    "original": "Original", "orig": "Original", "und": "Original",
    "zxx": "Original",
    "bengali": "Bengali", "bangla": "Bengali", "ben": "Bengali", "bn": "Bengali",
    "tamil": "Tamil", "tam": "Tamil", "ta": "Tamil",
    "telugu": "Telugu", "tel": "Telugu", "te": "Telugu",
    "malayalam": "Malayalam", "malyalam": "Malayalam", "mal": "Malayalam",
    "ml": "Malayalam",
    "punjabi": "Punjabi", "pan": "Punjabi", "pa": "Punjabi",
    "urdu": "Urdu", "urd": "Urdu", "ur": "Urdu",
    "arabic": "Arabic", "ara": "Arabic", "ar": "Arabic",
    "spanish": "Spanish", "spa": "Spanish", "es": "Spanish",
}
# More real language names the source uses; they sort after the priority list.
_EXTRA_LANG_ALIASES = {
    "kannada": "Kannada", "kan": "Kannada", "kn": "Kannada",
    "marathi": "Marathi", "mar": "Marathi", "mr": "Marathi",
    "gujarati": "Gujarati", "guj": "Gujarati", "gu": "Gujarati",
    "japanese": "Japanese", "jpn": "Japanese", "ja": "Japanese",
    "korean": "Korean", "kor": "Korean", "ko": "Korean",
    "chinese": "Chinese", "zho": "Chinese", "zh": "Chinese",
    "french": "French", "fra": "French", "fr": "French",
    "german": "German", "deu": "German", "de": "German",
    "italian": "Italian", "ita": "Italian", "it": "Italian",
    "portuguese": "Portuguese", "por": "Portuguese", "pt": "Portuguese",
    "russian": "Russian", "rus": "Russian", "ru": "Russian",
    "turkish": "Turkish", "tur": "Turkish", "tr": "Turkish",
    "indonesian": "Indonesian", "ind": "Indonesian", "id": "Indonesian",
    "spanishlatam": "Spanish", "latino": "Spanish", "ptbr": "Portuguese",
    "brazilian": "Portuguese",
    "filipino": "Filipino", "fil": "Filipino",
    "thai": "Thai", "tha": "Thai",
    "vietnamese": "Vietnamese", "vie": "Vietnamese",
}
# Non-Latin dub tags the source uses ("مدبلج للعربية" = Arabic dub). Without
# these the tag stayed in the card name and a second [Original] tag was added.
_LANG_SCRIPT = {
    "مدبلج": "Arabic", "مدبلجة": "Arabic", "العربية": "Arabic",
    "हिन्दी": "Hindi", "हिंदी": "Hindi", "தமிழ்": "Tamil",
    "తెలుగు": "Telugu", "മലയാളം": "Malayalam", "বাংলা": "Bengali",
}
_LANG_ALL = dict(_EXTRA_LANG_ALIASES)
_LANG_ALL.update(_LANG_ALIASES)
_LANG_ALIAS_ORDER = sorted(_LANG_ALL, key=len, reverse=True)
# Task 2 language priority; every other language sorts after these, by name.
_LANG_PRIORITY = ["Hindi", "English", "Original", "Bengali", "Malayalam",
                  "Tamil", "Telugu"]
_LANG_RANK = {name: i for i, name in enumerate(_LANG_PRIORITY)}


def canonical_language(value):
    """Language alias -> canonical name (hindi/hin/hi -> Hindi). '' if unknown."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        for item in value:
            found = canonical_language(item)
            if found:
                return found
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip().lower()
    if not text:
        return ""
    for tag, name in _LANG_SCRIPT.items():
        if tag in text:
            return name
    key = re.sub(r"[^a-z]", "", text)
    if key in _LANG_ALL:                 # exact alias: "hi", "mal", "zxx"
        return _LANG_ALL[key]
    for alias in _LANG_ALIAS_ORDER:      # label text: "hindi dub", "original audio"
        if re.search(r"\b%s\b" % re.escape(alias), text):
            return _LANG_ALL[alias]
    return ""


def language_rank(language):
    """Hindi 0, English 1, Original 2, Bengali 3 ... others after (7)."""
    return _LANG_RANK.get(canonical_language(language), len(_LANG_PRIORITY))


def language_tag(language):
    """'Hindi' -> '[Hindi]'; '' when the language is not known."""
    name = canonical_language(language)
    return "[%s]" % name if name else ""


_LANG_TAG_RE = re.compile(r"[\[\(\{]\s*([^\[\]\(\)\{\}]{2,30}?)\s*[\]\)\}]")
_SEASON_RE = re.compile(
    r"\bS(?:eason\s*)?(\d{1,2})(?:\s*[-–—]\s*S?(?:eason\s*)?(\d{1,2}))?\b", re.I)


def _strip_language_tags(title):
    """Remove only the bracketed tags that really name a language."""
    def _drop(match):
        tag = match.group(1)
        # "[Version française]" / "[Hindi dub]" are language notes, not title
        if canonical_language(tag) or re.search(
                r"\b(version|dub|dubbed|sub|subbed|audio)\b", tag, re.I):
            return " "
        return match.group(0)

    text = unescape(str(title or ""))
    return re.sub(r"\s+", " ", _LANG_TAG_RE.sub(_drop, text)).strip()


def stem_title(title):
    """Title without language tags and season suffix (for matching only)."""
    base = _strip_language_tags(title)
    base = _SEASON_RE.sub(" ", base)
    base = re.sub(r"\s+", " ", base).strip(" -–—:|!")
    return base or _strip_language_tags(title)


def season_label(title, fallback=""):
    """'Show S1-S4' -> 'S1-S4'; 'Show S5' -> 'S5'; else fallback."""
    match = _SEASON_RE.search(str(title or ""))
    if not match:
        return fallback
    first, last = match.group(1), match.group(2)
    return "S%s-S%s" % (first, last) if last else "S%s" % first


def _season_covers(label, se):
    """'S1-S4' covers 2; 'S5' covers only 5."""
    try:
        numbers = [int(n) for n in re.findall(r"S(\d{1,2})", str(label or ""), re.I)]
        wanted = int(se or 0)
    except ValueError:
        return False
    if not numbers or not wanted:
        return False
    if len(numbers) > 1:
        return min(numbers) <= wanted <= max(numbers)
    return numbers[0] == wanted


def display_name(title, language="", season=""):
    """'Show [Hindi] S1' stays clean: one language tag, one season range."""
    if not season:                 # keep the season the source title carries
        season = season_label(title)
    base = stem_title(title) or unescape(str(title or "")).strip()
    tag = language_tag(language)
    out = base + (" " + tag if tag else "")
    if season:
        out += " " + str(season)
    return re.sub(r"\s+", " ", out).strip()


_QUALITY_PATTERNS = (
    (r"\b(?:2160p?|4k|uhd)\b", "2160p"),
    (r"\b1440p?\b", "1440p"),
    (r"\b(?:1080p?|fhd|full ?hd)\b", "1080p"),
    (r"\b(?:720p?|hd)\b", "720p"),
    (r"\b(?:480p?|sd)\b", "480p"),
    (r"\b360p?\b", "360p"),
)


def extract_quality(text):
    """'480,720,1080' / '1080p' / 'FHD' -> '1080p'. '' when not stated."""
    raw = str(text or "").lower()
    for pattern, label in _QUALITY_PATTERNS:
        if re.search(pattern, raw):
            return label
    heights = [int(n) for n in re.findall(r"\b(\d{3,4})\b", raw)]
    heights = [n for n in heights if n in (360, 480, 540, 720, 1080, 1440, 2160)]
    return "%dp" % max(heights) if heights else ""


def quality_height(quality):
    match = re.search(r"(\d{3,4})", str(quality or ""))
    return int(match.group(1)) if match else 0


_MAX_QUALITY_HEIGHT = 1080


def _cap_rows(rows):
    """Keep only rows up to 1080p (the highest card offered). Rows with no
    stated quality stay; everything above 1080p is dropped."""
    out = []
    for row in (rows or []):
        if not row:
            continue
        height = quality_height(extract_quality((row or {}).get("resolutions")))
        if height and height > _MAX_QUALITY_HEIGHT:
            continue
        out.append(row)
    return out


_SOURCE_TYPES = (
    (r"\bweb[\s._-]?dl\b", "WEB-DL"),
    (r"\bweb[\s._-]?rip\b", "WEBRip"),
    (r"\bbd[\s._-]?rip\b", "BDRip"),
    (r"\bblu[\s._-]?ray\b", "BluRay"),
    (r"\bhd[\s._-]?rip\b", "HDRip"),
    (r"\bhd[\s._-]?tv\b", "HDTV"),
    (r"\bdvd[\s._-]?rip\b", "DVDRip"),
)


def extract_source_type(text):
    """'WEB-DL' / 'BluRay' / ... only when the source really states it."""
    raw = str(text or "").lower()
    for pattern, label in _SOURCE_TYPES:
        if re.search(pattern, raw):
            return label
    return ""


def build_description(language="", quality="", source_type="", season="",
                      extra=()):
    """'Language: Hindi | Quality: 1080p | Type: WEB-DL | Season: S1-S4'."""
    parts = []
    name = canonical_language(language)
    if name:
        parts.append("Language: " + name)
    if quality:
        parts.append("Quality: " + quality)
    if source_type:
        parts.append("Type: " + source_type)
    if season:
        parts.append("Season: " + str(season))
    for item in extra or ():
        item = str(item or "").strip()
        if item:
            parts.append(item)
    seen, out = set(), []
    for part in parts:               # never show the same fact twice
        if part.lower() not in seen:
            seen.add(part.lower())
            out.append(part)
    return " | ".join(out)


def stream_sort_key(card):
    """Language priority first, then the best quality."""
    return card.get("_sort") or (len(_LANG_PRIORITY), 0, "", "")


# Task 2 §6 names, kept for the reference spelling.
languageTag = language_tag
canonicalLanguage = canonical_language
languageRank = language_rank
stemTitle = stem_title
extractQuality = extract_quality
extractSourceType = extract_source_type
buildDescription = build_description
displayName = display_name

# --------------------------------------------------------------------------
# 9b. playback engine — direct CDN URLs, source headers, optional proxy
# --------------------------------------------------------------------------
_FORMAT_EXT = {"mp4": "mp4", "hls": "m3u8", "dash": "mpd", "mkv": "mkv",
               "webm": "webm"}
_HOST_NEEDS_HEADERS = {}      # CDN host -> bool (6h)


def stream_format(source):
    """Genuine format of one source: mp4 / hls / dash / mkv / webm, else ''."""
    source = source or {}
    url = str(source.get("url") or "").strip()
    flag = str(source.get("format") or source.get("type") or "").strip().lower()
    ext = os.path.splitext(urlparse(url).path)[1].lower()
    if ext == ".m3u8" or flag in ("hls", "m3u8", "application/vnd.apple.mpegurl"):
        return "hls"
    if ext == ".mpd" or flag in ("dash", "mpd", "application/dash+xml"):
        return "dash"
    if ext in (".mp4", ".m4v") or flag in ("mp4", "m4v"):
        return "mp4"
    if ext == ".mkv" or flag == "mkv":
        return "mkv"
    if ext == ".webm" or flag == "webm":
        return "webm"
    return ""                       # unknown: never label it MP4


def stream_filename(name, quality="", fmt=""):
    """behaviorHints.filename, e.g. 'Movie [Hindi] 1080p.mp4'."""
    ext = _FORMAT_EXT.get(fmt or "")
    if not ext:
        return ""
    base = re.sub(r'[\\/:*?"<>|]', "", str(name or "")).strip() or "video"
    return "%s%s.%s" % (base, (" " + quality) if quality else "", ext)


def url_expired(url, skew=60):
    """True when a signed URL's own expiry stamp is in the past."""
    try:
        query = parse_qs(urlparse(str(url or "")).query)
    except ValueError:
        return False
    for key in ("Expires", "expires", "expire", "e"):
        value = (query.get(key) or [""])[0]
        if value.isdigit():
            stamp = int(value)
            if stamp > 10 ** 12:
                stamp //= 1000
            return stamp - skew < time.time()
    policy = (query.get("Policy") or query.get("policy") or [""])[0]
    if policy:
        try:
            text = _b64d(policy).decode(errors="replace")
        except Exception:
            return False
        match = re.search(r"DateLessThan[^0-9]{1,12}(\d{9,14})", text)
        if match:
            stamp = int(match.group(1))
            if stamp > 10 ** 12:
                stamp //= 1000
            return stamp - skew < time.time()
    return False


def cdn_needs_headers(url):
    """Would a NORMAL player request fail on this URL? Probed once per host.

    bcdn.hakunaymatata.com answers 428 to every User-Agent but the app's and
    429 as soon as a Referer/Origin is present. A player (Stremio, Nuvio,
    ExoPlayer, VLC) sends its own UA, so that request decides: when it fails
    and the app UA works, the card must carry the app UA or ride /proxy.
    """
    try:
        host = urlparse(url).netloc.lower()
    except ValueError:
        return False
    if not host:
        return False
    hit, value = _cache_get(_HOST_NEEDS_HEADERS, host)
    if hit:
        return value
    needs = False
    try:
        probe = requests.get(url, headers={"Range": "bytes=0-1",
                                           "User-Agent": _WEB_UA},
                             timeout=8, allow_redirects=True)
        if probe.status_code >= 400:
            h = {"Range": "bytes=0-1"}
            h.update(cdn_request_headers(url))
            retry = requests.get(url, headers=h, timeout=8, allow_redirects=True)
            needs = retry.status_code in (200, 206)
    except requests.RequestException:
        return False                 # unknown -> assume direct works
    _cache_put(_HOST_NEEDS_HEADERS, host, needs, 6 * 3600)
    return needs


def cdn_request_headers(url):
    """Extra request headers a player must send for this CDN.

    The app UA alone works on bcdn.hakunaymatata.com; the site's Referer and
    Origin make that CDN answer 429, so they must NOT be sent there.
    """
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        host = ""
    if host.startswith("bcdnxw."):
        # web-API files: a normal browser UA plus the site Referer works
        return {"User-Agent": H5_UA, "Referer": H5_SITE + "/",
                "Origin": H5_SITE}
    if host.endswith("hakunaymatata.com"):
        return {"User-Agent": UA_APP}
    return dict(CDN_HEADERS)


def proxy_allowed(url):
    """Only the source's own CDN hosts may be proxied."""
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return any(host == name or host.endswith("." + name) for name in _PROXY_HOSTS)


def proxy_url(url, sid=None, se=0, ep=0):
    """Proxy token. It also carries the source id and episode, so the proxy
    can mint a FRESH signed URL when the old signature has expired (they
    live about an hour, and a player may hold the link much longer)."""
    if sid:
        payload = json.dumps({"u": url, "s": str(sid),
                              "se": int(se or 0), "ep": int(ep or 0)})
    else:
        payload = url
    token = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return "/proxy/" + token


def _fresh_source_url(sid, se, ep, old):
    """Drop the cached rows for this entry and return a newly signed URL."""
    try:
        _UGC_SRC_CACHE.pop((str(sid), int(se or 0), int(ep or 0)), None)
        for row in _ugc_sources(sid, se, ep):
            url = str(row.get("url") or "")
            if url and url != old:
                return url
    except Exception:
        pass
    return None


def playback_target(play, sid, se, ep):
    """Where the player should read one stream from.

    Direct signed CDN URL by default; /proxy only when STREAM_PROXY=on.
    DASH sources that need the platform's signed cookies go through the
    text-only HLS bridge (/hls/...) — the video bytes still come from the CDN.
    """
    play = play or {}
    fmt = stream_format(play)
    url = str(play.get("url") or "").strip()
    if fmt == "dash" and play.get("signCookie"):
        return {"url": "/hls/%s/%d/%d/master.m3u8" % (sid, se, ep),
                "fmt": "hls", "needs_headers": False}
    if not url.startswith(("http://", "https://")):
        return None
    if url_expired(url):
        return None                  # stale signature: re-resolve fresh
    special = cdn_needs_headers(url)
    if (STREAM_PROXY_ON or (STREAM_PROXY_AUTO and special)) and proxy_allowed(url):
        return {"url": proxy_url(url, sid, se, ep), "fmt": fmt,
                "needs_headers": False}
    return {"url": url, "fmt": fmt, "needs_headers": special}


# --------------------------------------------------------------------------
# 9c. real source engine — the app's UGC download catalogue
# play-info answers a guest with a decoy: one 23 s, <1 MB clip for every
# title (the vendor's "update the app" notice). The app's own download path
# is not gated, so the real files come from there:
#   ugc/video/first-by-subject    -> ugcVideoId (+ collection for series)
#   ugc/video/download            -> items[].resources[] (url/size/duration)
#   ugc/collection/download-list  -> one item per episode ("S1EP1")
# Those URLs sit on bcdn.hakunaymatata.com and expire in about one hour.
# --------------------------------------------------------------------------
_UGC_SRC_CACHE = {}       # (sid, se, ep) -> [resource]  (10 min)
_UGC_VID_CACHE = {}       # sid -> first-by-subject     (30 min)
_UGC_COLL_CACHE = {}      # (cid, page, size) -> [item] (30 min)
_UGC_MAX_PAGES = 40       # fallback scan limit (800 episodes)
_DECOY_HOST = "macdn.aoneroom.com"
_DECOY_MAX_DUR = 119      # the decoy clip is 23 s; real files are minutes
_UGC_URL_TTL = 5400       # bcdn ?t= stamp: re-mint well before it dies


def _ugc_url_dead(url):
    """bcdn URLs carry ?t=<mint epoch>. The platform sometimes hands out a
    URL that is already tens of minutes old, so use a wide window."""
    try:
        query = parse_qs(urlparse(str(url or "")).query)
        stamp = (query.get("t") or [""])[0]
    except ValueError:
        return False
    return stamp.isdigit() and int(stamp) + _UGC_URL_TTL < time.time()


def _ugc_first(sid):
    key = str(sid)
    hit, val = _cache_get(_UGC_VID_CACHE, key)
    if hit:
        return val
    val = api_call("GET", "/wefeed-mobile-bff/ugc/video/first-by-subject"
                          "?subjectId=%s" % sid)
    if val is None:
        return None
    _cache_put(_UGC_VID_CACHE, key, val, 1800)
    return val


def _ugc_ep_no(text):
    """'S1EP1' / 'S01EP01' -> (1, 1); anything else -> None."""
    match = re.search(r"S(\d{1,2})\s*EP\s*(\d{1,4})", str(text or ""), re.I)
    return (int(match.group(1)), int(match.group(2))) if match else None


def _ugc_download(ugc_id):
    d = api_call("GET", "/wefeed-mobile-bff/ugc/video/download?ugcVideoId=%s"
                        % ugc_id)
    return (d or {}).get("items") or []


def _ugc_page(cid, page, per_page=20):
    """One page of a UGC collection (cached 30 min)."""
    key = (str(cid), int(page), int(per_page))
    hit, val = _cache_get(_UGC_COLL_CACHE, key)
    if hit:
        return val
    d = api_call("GET", "/wefeed-mobile-bff/ugc/collection/download-list"
                        "?collectionId=%s&page=%d&perPage=%d"
                        % (cid, page, per_page))
    items = (d or {}).get("items") or []
    if items:
        _cache_put(_UGC_COLL_CACHE, key, items, 1800)
    return items


def _ugc_item_at(cid, index):
    """The episode at one list position: page = index + 1 with perPage 1."""
    items = _ugc_page(cid, index + 1, 1)
    return items[0] if items else None


def _ugc_episode(cid, se, ep, total=0):
    """Find one episode of an ordered UGC collection.

    The list holds hundreds of episodes (Bigg Boss: 854) and the endpoint
    caps a page at 50 items. Pages are bisected and then scanned, so an
    episode costs about six calls instead of one per steep fraction of the
    list. The perPage=1 bisection is kept as the fallback.
    """
    wanted = (int(se), int(ep or 1))
    per = 50
    pages = int(math.ceil(float(total) / per)) if total and total > 0 else 0
    if pages:
        lo, hi = 1, pages
        while lo <= hi:
            mid = (lo + hi) // 2
            items = _ugc_page(cid, mid, per)
            if not items:
                break
            first_key = _ugc_ep_no(items[0].get("epTitle"))
            last_key = _ugc_ep_no(items[-1].get("epTitle"))
            if first_key is None or last_key is None:
                break
            if wanted < first_key:
                hi = mid - 1
            elif wanted > last_key:
                lo = mid + 1
            else:
                for item in items:
                    if _ugc_ep_no(item.get("epTitle")) == wanted:
                        return item
                break
    if total > 0:
        lo, hi = 0, int(total)
        while lo < hi:
            mid = (lo + hi) // 2
            key = _ugc_ep_no((_ugc_item_at(cid, mid) or {}).get("epTitle"))
            if key is None:
                break
            if key < wanted:
                lo = mid + 1
            else:
                hi = mid
        else:
            if lo < int(total):
                item = _ugc_item_at(cid, lo)
                if _ugc_ep_no((item or {}).get("epTitle")) == wanted:
                    return item
    with ThreadPoolExecutor(max_workers=6) as ex:
        pages = list(ex.map(lambda page: _ugc_page(cid, page),
                            range(1, _UGC_MAX_PAGES + 1)))
    for items in pages:
        for item in items:
            if _ugc_ep_no(item.get("epTitle")) == wanted:
                return item
        if len(items) < 20:
            break
    return None


def _ugc_real(res):
    """Drop the decoy clip and anything without a usable signed URL."""
    url = str((res or {}).get("url") or "").strip()
    if not url.startswith("https://"):
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if host == _DECOY_HOST or host.endswith("." + _DECOY_HOST):
        return False
    try:
        duration = int(float((res or {}).get("duration") or 0))
    except (TypeError, ValueError):
        duration = 0
    if 0 < duration <= _DECOY_MAX_DUR:
        return False
    return True


def _ugc_sources(sid, se=0, ep=0):
    """Real playable resources for one version, best quality first.

    Cached 10 minutes only: the CDN signature lives about an hour, and an
    expired one is never handed to the player.
    """
    key = (str(sid), int(se or 0), int(ep or 0))
    hit, val = _cache_get(_UGC_SRC_CACHE, key)
    if hit:
        if not any(_ugc_url_dead(r.get("url") or "") for r in val):
            return val
    first = _ugc_first(sid)
    if not first:
        return []
    items = []
    coll = first.get("belongToCollection") or {}
    if se and coll.get("collectionId"):
        item = _ugc_episode(coll["collectionId"], se, ep or 1,
                            int(coll.get("videoNum") or 0))
        if not item:
            return []          # never hand over a different episode
        items = [item]
    else:
        items = _ugc_download(first.get("ugcVideoId"))
    out = []
    for item in items:
        for res in (item.get("resources") or []):
            if not _ugc_real(res):
                continue
            row = dict(res)
            row["_item_title"] = str(item.get("title") or "")
            out.append(row)
    out.sort(key=lambda r: -quality_height(
        extract_quality(r.get("resolutions"))))
    out = _cap_rows(out)
    seen, uniq = set(), []
    for row in out:                    # one entry per quality, best first
        quality = extract_quality(row.get("resolutions"))
        if quality in seen:
            continue
        seen.add(quality)
        uniq.append(row)
    if uniq:
        _cache_put(_UGC_SRC_CACHE, key, uniq, 600)
    return uniq


def _language_of(label, title=""):
    """Audio language of one version: title tag first, then the dub label."""
    for tag in _LANG_TAG_RE.findall(str(title or "")):
        name = canonical_language(tag)
        if name:
            return name
    return canonical_language(label) or "Original"


def _is_h264(row):
    """True when this source row is H.264 (plays in every player)."""
    return str((row or {}).get("codecName") or "").lower() in (
        "h264", "avc", "avc1")


def _card_from(play, pi, target, sid, label, subject_title, title, ctype, se,
               use_se, use_ep, caps):
    """One Stremio card for one source row; every value comes from the source."""
    series = ctype == "series"
    language = _language_of(label, subject_title)
    quality = (extract_quality(play.get("resolutions"))
               or extract_quality((pi or {}).get("displayResolutions"))
               or extract_quality(subject_title))
    source_type = extract_source_type(" ".join(
        [str(play.get(key) or "") for key in
         ("mainName", "name", "quality", "idType", "_item_title")]
        + [str((pi or {}).get("title") or ""), subject_title or "", title or ""]))
    season = ""
    if series:
        want = "S%d" % se if se else ""
        named = season_label(subject_title)
        if want and named and not _season_covers(named, se):
            season = want      # the source title names another season
        else:
            season = named or want
    codec = _CODEC_LABEL.get(str(play.get("codecName") or "").lower(), "")
    name = display_name(subject_title or title, language, season)
    card = {
        "name": name,
        "title": name,
        "description": build_description(language, quality, source_type, season,
                                         ["Codec: " + codec] if codec else []),
        "url": target["url"],
        "behaviorHints": {
            "notWebReady": target["needs_headers"],
            "isBingeable": series,
            "bingeGroup": "moviebox|%s|%s|%s" % (
                (stem_title(title) or title or "").lower(), language, quality),
        },
    }
    filename = stream_filename(name, quality, target["fmt"])
    if filename:
        card["behaviorHints"]["filename"] = filename
    if target["needs_headers"]:
        card["behaviorHints"]["proxyHeaders"] = {
            "request": cdn_request_headers(play.get("url") or "")}
    if caps is None:
        source_id = play.get("id")
        try:
            caps = fetch_captions(sid, source_id) or []
        except Exception:
            caps = []
    subs = [{"url": "/sub/%s/%d/%d/%s.vtt" % (sid, use_se, use_ep, c.get("lan")),
             "lang": _LANG3.get(c.get("lan"), c.get("lan")),
             "id": "mbx-%s" % c.get("lan")}
            for c in (caps or []) if c.get("lan")]
    if subs:
        card["subtitles"] = subs
    card["_sort"] = (language_rank(language), -quality_height(quality),
                     quality or "", source_type or "")
    return card


def _resolve_entry(pair, se, ep, ctype, title, year, caps=None):
    """One Stremio card per language version, MovieBox-style naming.

    The real file comes from the app's UGC download catalogue. play-info is
    only a fallback, and its decoy answers (23 s, under 1 MB) are dropped,
    so a title without a real source shows no card instead of the advert.

    When the best source is HEVC and the same version also exists as H.264,
    that copy gets its own card: many players (Stremio web, Windows without
    the HEVC extension) cannot decode HEVC, so the H.264 card is the one
    that actually plays. The description shows the real quality and codec.
    """
    sid, label, subject_title = pair
    series = ctype == "series"
    use_se, use_ep = (se, ep) if series else (0, 0)
    sources = _ugc_sources(sid, use_se, use_ep)
    pi, play = None, None
    if sources:
        play = sources[0]
    else:
        pi = _cached_play(sid, se if series else None, ep if series else None)
        if not pi:
            return None
        cands = [c for c in (pi.get("streams") or [])
                 if _ugc_real(c) or (stream_format(c) == "dash"
                                     and c.get("signCookie"))]
        cands = _cap_rows(cands)
        if not cands:
            return None            # only the decoy / above-1080p is on offer
        play = cands[0]
    target = playback_target(play, sid, use_se, use_ep)
    if not target:
        return None
    if target["url"].startswith("/hls/"):
        # A bridge card that cannot build its master playlist is a dead card.
        # Check it here (cached MPD) instead of handing the player a 404.
        try:
            if _lazy_hls(sid, use_se, use_ep, "master") is None:
                return None
        except Exception:
            return None
    card = _card_from(play, pi, target, sid, label, subject_title, title,
                      ctype, se, use_se, use_ep, caps)
    cards = [card]
    if sources and not _is_h264(play):
        alt = next((r for r in sources if _is_h264(r)), None)
        if alt:
            alt_target = playback_target(alt, sid, use_se, use_ep)
            if alt_target and alt_target["url"] != card["url"]:
                cards.append(_card_from(alt, pi, alt_target, sid, label,
                                        subject_title, title, ctype, se,
                                        use_se, use_ep, caps))
    return cards

def _lazy_hls(sid, se, ep, file):
    """Stateless HLS: derive playlists from (sid, se, ep) via cached
    play-info + cached MPD. No session store — survives restarts and keeps
    signing cookies fresh for long playback sessions."""
    pi = _cached_play(sid, se or None, ep or None)
    # The card is built from the first DASH candidate that carries a signed
    # cookie, and play-info usually lists a 23s decoy clip FIRST. Taking
    # streams[0] here picked the decoy, found no cookie and answered 404 —
    # the Bigg Boss card was there but could never play.
    streams = (pi or {}).get("streams") or []
    pl = next((c for c in streams if c.get("signCookie")), None)
    if pl is None and streams:
        pl = streams[0]
    ck = (pl or {}).get("signCookie") or ""
    if not ck:
        return None
    cf = _cf_parts(ck)
    pol = (cf or {}).get("CloudFront-Policy")
    dash = _dash_base(pol) if pol else None
    if not dash:
        return None
    mpd = get_mpd_info(dash, ck)
    if not mpd:
        return None
    sess = {"dash": dash, "cf": cf, "mpd": mpd}
    if file == "master":
        subs = []
        try:
            subs = [c.get("lan") for c in fetch_captions(sid, pl.get("id"))
                    if c.get("lan")]
        except Exception:
            pass
        return hls_master(sess, subs)
    kind, idx = file[0], int(file[1:])
    reps = mpd["audio"] if kind == "a" else mpd["video"]
    if idx >= len(reps):
        return None
    return hls_media(sess, reps[idx]["id"], kind)

_ALT_CACHE = {}          # (ctype, tmdb_id) -> alternative titles (24h)
_JUNK_RE = re.compile(r"\b(review|trailer|teaser|recap|explained|full movie|cam)\b", re.I)

def _alt_titles(ctype, tmdb_id):
    """Latin-script alternative titles from TMDB (localised-name rescue:
    IMDb calls a show "Back to Work!" while the platform lists it as
    "See You at Work Tomorrow!")."""
    tmdb_id = str(tmdb_id or "").strip()
    if not tmdb_id:
        return []
    key = (ctype, tmdb_id)
    hit, val = _cache_get(_ALT_CACHE, key)
    if hit:
        return val
    try:
        u = "%s/%s/%s/alternative_titles?api_key=%s" % (
            "https://api.themoviedb.org/3",
            "movie" if ctype == "movie" else "tv", tmdb_id, TMDB_API_KEY)
        d = requests.get(u, timeout=10).json()
        en, other, seen = [], [], set()
        for t in (d.get("titles") or d.get("results") or []):
            ttl = (t.get("title") or t.get("name") or "").strip()
            if (not ttl or ttl in seen or not ttl.isascii()
                    or not re.search(r"[a-z]", ttl, re.I)):
                continue
            seen.add(ttl)
            # English-market titles first; romanizations ("Nae-il-do...")
            # are weak platform-search terms, keep them as last resort
            (en if (t.get("iso_3166_1") or "").upper() in ("US", "GB", "WW")
             else other).append(ttl)
        out = (en + other)[:6]
    except Exception:
        out = []
    _cache_put(_ALT_CACHE, key, out, 24 * 3600)
    return out

def _ftokens(t):
    """Punctuation-free token set ("Tomorrow's Work!" -> {tomorrow, s, work})
    — punctuation would otherwise break token equality."""
    return set(re.findall(r"[a-z0-9]+", clean_title(t or "").lower()))

def _fuzzy_match(subjects, query, year, subject_type):
    """Junk-guarded fuzzy match for the alt-title rescue: >=2 shared title
    tokens, >=50% of the query covered, year within +/-1, and the candidate
    must not be review/trailer/recap junk."""
    q = _ftokens(query)
    hits = []
    for s in subjects:
        if int(s.get("subjectType") or 0) != subject_type:
            continue
        t = s.get("title") or ""
        if _JUNK_RE.search(t):
            continue
        ctoks = _ftokens(t)
        shared = {w for w in (q & ctoks) if len(w) > 2}
        if len(shared) < 2 or len(shared) / max(len(q), 1) < 0.5:
            continue
        sy = _year_of(s.get("releaseDate"))
        if year and sy and abs(int(sy) - int(year)) > 1:
            continue
        label = (s.get("corner") or "").strip() or "Original"
        hits.append((s, label))
    return hits[:2]

# --------------------------------------------------------------------------
# 9d. direct-CDN engine — the site's own web API (h5-api.aoneroom.com)
#
# movieboxonline.net itself calls this BFF from the browser. Its play
# endpoint lists ordinary MP4 files (H.264, several qualities) for every
# dub and every season, and the CDN accepts them as soon as the request
# carries a movieboxonline.net Referer. The mobile app API used before this
# only offered HEVC files behind a UA-locked host, so many titles could not
# play. This engine needs no video proxy: the player reads the CDN directly
# and only the small JSON calls touch the platform.
# --------------------------------------------------------------------------
H5_API = "https://h5-api.aoneroom.com"
H5_SITE = SITES["moviebox"]
H5_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
         "Chrome/152.0.0.0 Safari/537.36")
_H5_TOKEN = [None, 0.0]          # anonymous JWT + its mint time (6h)
_H5_TOKEN_FAIL = [0.0]           # last failed token discovery (10s cooldown)
_H5_LCK = threading.Lock()
_H5_SEARCH = {}                  # keyword -> items (10 min)
_H5_DETAIL = {}                  # detailPath -> subject (30 min)
_H5_PLAY = {}                    # (sid, dp, se, ep) -> [row] (10 min)
_H5_SUBS = {}                    # (sid, se, ep) -> [lang] (1h)
_H5_CARD_TTL = 900               # signed CDN links die after a few hours
_H5_LAST = {}                    # last web-API failure (shown by /debug/stream)


def _h5_headers(referer=None):
    return {"User-Agent": H5_UA, "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Client-Info": '{"timezone":"Asia/Kolkata"}',
            "X-Request-Lang": "en",
            "Origin": H5_SITE, "Referer": referer or (H5_SITE + "/")}


def _jwt_exp(tok):
    try:
        seg = str(tok or "").split(".")[1]
        seg += "=" * ((4 - len(seg) % 4) % 4)
        return float(json.loads(base64.urlsafe_b64decode(seg).decode()).get("exp") or 0)
    except Exception:
        return 0.0


def _h5_note_token(tok):
    """Cache a bench-minted JWT without taking the token lock (probe threads
    call this while _h5_token holds the lock)."""
    if not tok:
        return
    now = time.time()
    if not _H5_BENCH_JWT[0] or _H5_BENCH_JWT[1] < now - 60:
        _H5_BENCH_JWT[0], _H5_BENCH_JWT[1] = tok, now
    if not _H5_TOKEN[0]:
        _H5_TOKEN[0], _H5_TOKEN[1] = tok, now


def _h5_probe(u=None, timeout=3):
    """Verify exit `u` (None = direct) on the REAL H5 flow like the site:
    1) search-suggest mints the x-user JWT (3 s timeout)
    2) subject/search proves the search path returns items (4 s timeout)
    Returns (u, token, rtt_ms) on success, else None."""
    t0 = time.time()
    ts = int(t0)
    ctoken = "%d,%s" % (ts, hashlib.md5(str(ts)[::-1].encode()).hexdigest())
    kw = {"proxies": {"http": u, "https": u}} if u else {}
    h = _h5_headers()
    h["X-Client-Token"] = ctoken
    h["Authorization"] = ""
    try:
        r = requests.post(H5_API + "/wefeed-h5api-bff/subject/search-suggest",
                          headers=h, data=json.dumps({"keyword": "a", "perPage": 1}),
                          timeout=timeout, **kw)
        if r.status_code >= 400:
            return None
        xu = r.headers.get("x-user") or ""
        if not xu:
            return None
        try:
            tok = json.loads(xu).get("token") or ""
        except Exception:
            tok = ""
        if not tok:
            return None
        rtt = int((time.time() - t0) * 1000)
        h2 = _h5_headers()
        h2["Authorization"] = "Bearer " + tok
        r2 = requests.post(
            H5_API + "/wefeed-h5api-bff/subject/search",
            headers=h2,
            data=json.dumps({"keyword": "conan", "page": 1,
                             "perPage": 0, "subjectType": 0}),
            timeout=timeout + 1.5, **kw)
        if r2.status_code >= 400:
            return None
        d = r2.json()
        if int(d.get("code") or 0) != 0:
            return None
        if not (((d.get("data") or {}).get("items")) or []):
            return None
        _h5_note_token(tok)
        return (u, tok, rtt)
    except Exception:
        return None


def _h5_token(force=False):
    """Anonymous JWT for the web BFF (same handshake the site's page uses).

    Reuses a fresh bench-minted JWT when available; otherwise probes direct
    and then all known exits in parallel, with a 10 s failure cooldown.
    """
    with _H5_LCK:
        now = time.time()
        if not force:
            for cand, t in ((_H5_BENCH_JWT[0], _H5_BENCH_JWT[1]),
                            (_H5_TOKEN[0], _H5_TOKEN[1])):
                if not cand or now - t > 6 * 3600:
                    continue
                exp = _jwt_exp(cand)
                if exp and exp <= now + 120:
                    continue
                return cand
            if now - _H5_TOKEN_FAIL[0] < 10:
                return _H5_BENCH_JWT[0] or _H5_TOKEN[0]

        # Direct (or MOVIEBOX_PROXY) first: cheap when IP is not blocked.
        plat_url = (_PLAT_PROXIES or {}).get("http")
        res = _h5_probe(plat_url, 3)
        if res:
            tok = res[1]
            _H5_PROXY[0] = plat_url or None
            _H5_TOKEN[0], _H5_TOKEN[1] = tok, now
            _H5_BENCH_JWT[0], _H5_BENCH_JWT[1] = tok, now
            _H5_TOKEN_FAIL[0] = 0.0
            return tok

        # Parallel exit discovery: test every known pool proxy at once.
        bad = {u for u, t in _POOL_BAD.items() if t > now}
        urls = []
        ent = _H5_ROUTE.get("__token__")
        if ent and ent[1] > now:
            urls.append(ent[0])
        hp = _H5_PROXY[0]
        if hp:
            urls.append(hp)
        for src in (_H5_POOL[0], _pool_all()):
            for u in src:
                if u:
                    urls.append(u)
        if plat_url:
            urls.append(plat_url)
        clean = []
        for u in urls:
            if u and u not in clean and u not in bad:
                clean.append(u)
        if clean:
            ex = ThreadPoolExecutor(max_workers=min(32, len(clean)))
            futs = {ex.submit(_h5_probe, u, 3): u for u in clean}
            deadline = time.time() + 6.0
            try:
                while futs:
                    left = deadline - time.time()
                    if left <= 0:
                        break
                    done, _ = wait(futs, timeout=left,
                                   return_when=FIRST_COMPLETED)
                    if not done:
                        break
                    for f in done:
                        futs.pop(f, None)
                        try:
                            res = f.result()
                        except Exception:
                            continue
                        if res:
                            u, tok, ms = res
                            _H5_PROXY[0] = u
                            _H5_TOKEN[0], _H5_TOKEN[1] = tok, now
                            _H5_BENCH_JWT[0], _H5_BENCH_JWT[1] = tok, now
                            _H5_TOKEN_FAIL[0] = 0.0
                            _POOL_LASTOK[u] = now
                            _POOL_STATS.setdefault(u, {"ok": 0, "fail": 0, "lat": ms})
                            return tok
            finally:
                for f in futs:
                    f.cancel()
                ex.shutdown(wait=False)
        _H5_TOKEN_FAIL[0] = time.time()
        return _H5_BENCH_JWT[0] or _H5_TOKEN[0]


def _h5_pick_mode():
    """Fallback egress for blocked web-BFF calls: proxy pool first, then
    Scrape.do when its token is set. None = no fallback configured."""
    if _pool_all():
        return "pool"
    if _SCRAPEDO_TOKEN:
        return "sd"
    return None


def _h5_http(method, path, headers, body, timeout, mode):
    """One web-BFF HTTP call through the chosen egress."""
    url = H5_API + path
    data = json.dumps(body) if body is not None else None
    if mode == "sd":
        return _sd_fetch(method, url, headers, data, timeout=timeout)
    if mode == "pool":
        now = time.time()
        with _FREE_POOL_LOCK:
            hp = _H5_PROXY[0]
            if hp and _POOL_BAD.get(hp, 0.0) > now:
                _H5_PROXY[0] = hp = None
        if hp:
            px = {"http": hp, "https": hp}
            _POOL_TLS.url = hp
            _POOL_TLS.t_req = now
        else:
            px = _pool_pick(spread=True)
        return requests.request(method, url, headers=headers, data=data,
                                timeout=min(timeout, 4), proxies=px)
    kw = {"proxies": _PLAT_PROXIES} if _PLAT_PROXIES else {}
    return requests.request(method, url, headers=headers, data=data,
                            timeout=timeout, **kw)


def _h5_plan(mode):
    """Egress steps for one fallback mode: pool exits first, then Scrape.do
    when its token is set, then direct."""
    if mode == "sd":
        return ["sd", "direct"]
    if mode == "pool":
        return ["pool"] + (["sd"] if _SCRAPEDO_TOKEN else []) + ["direct"]
    return ["direct"]


def _h5_pool_exits(route, n, exclude=None):
    """Pick up to n distinct healthy exits: route sticky, H5 proxy, fastest
    verified H5 exits, then remaining pool exits. Returns least-bad fallback
    when everything is benched."""
    now = time.time()
    exclude = exclude or set()
    with _FREE_POOL_LOCK:
        bad = {u for u, t in _POOL_BAD.items() if t > now}
        h5 = list(_H5_POOL[0])
        allp = list(_pool_all())
    out = []

    def add(u):
        if u and u not in exclude and u not in bad and u not in out:
            out.append(u)

    ent = _H5_ROUTE.get(route)
    if ent and ent[1] > now:
        add(ent[0])
    add(_H5_PROXY[0])

    def lat(u):
        st = _POOL_STATS.get(u) or {}
        return st.get("lat") if st.get("lat") is not None else 99999

    for u in sorted(h5, key=lat):
        add(u)
    if len(out) < n:
        for u in sorted([x for x in allp if x not in h5], key=lat):
            add(u)
    if len(out) < n:
        rest = [u for u in allp if u not in exclude and u not in out]
        rest.sort(key=lambda u: _POOL_BAD.get(u, 0.0))
        for u in rest:
            out.append(u)
            if len(out) >= n:
                break
    return out[:n]


def _h5_pool_burst(method, path, body, referer, tok, timeout):
    """Hedged pool call: up to 3 different exits, staggered 650 ms apart.
    The first exit that answers with code 0 and JSON wins; sibling exits are
    cancelled/ignored. Returns (kind, r, data):
      ("ok", resp, data) | ("unauth", resp, None) | ("fail", resp, None)
      | (None, None, None) when no exit is available."""
    route = path.split("?")[0]
    exits = _h5_pool_exits(route, 3)
    if not exits:
        return None, None, None
    stop = threading.Event()
    lock = threading.Lock()
    state = {"last": None, "unauth": None}
    tmo = max(1.5, min(float(timeout), 4.0))

    def attempt(u, delay):
        if delay and stop.wait(delay):
            return None
        if stop.is_set():
            return None
        h = _h5_headers(referer)
        if tok:
            h["Authorization"] = "Bearer " + tok
        data = json.dumps(body) if body is not None else None
        t0 = time.time()
        try:
            r = requests.request(method, H5_API + path, headers=h, data=data,
                                 timeout=tmo,
                                 proxies={"http": u, "https": u})
        except requests.RequestException:
            _pool_mark_bad(u, "dead")
            return ("fail", None, None)
        code = r.status_code
        if code == 401:
            with lock:
                state["unauth"] = r
            return ("unauth", r, None)
        if code in (403, 406):
            _pool_mark_bad(u, "block")
            with lock:
                state["last"] = r
            return ("fail", r, None)
        if code >= 400:
            _pool_mark_bad(u, "dead")
            with lock:
                state["last"] = r
            return ("fail", r, None)
        try:
            d = r.json()
        except Exception:
            _pool_mark_bad(u, "dead")
            with lock:
                state["last"] = r
            return ("fail", r, None)
        if int(d.get("code") or 0) != 0:
            _pool_mark_bad(u, "dead")
            with lock:
                state["last"] = r
            return ("fail", r, None)
        if stop.is_set():
            return None
        stop.set()
        ms = int((time.time() - t0) * 1000)
        _pool_mark_good(u, ms)
        _H5_PROXY[0] = u
        _H5_ROUTE[route] = (u, time.time() + 45)
        return ("ok", r, d)

    ex = ThreadPoolExecutor(max_workers=len(exits))
    futs = [ex.submit(attempt, u, i * 0.65) for i, u in enumerate(exits)]
    deadline = time.time() + tmo + 0.65 * (len(exits) - 1) + 0.6
    win = None
    pending = set(futs)
    try:
        while pending and time.time() < deadline:
            done, pending = wait(pending, timeout=max(0.05, deadline - time.time()),
                                 return_when=FIRST_COMPLETED)
            for f in done:
                try:
                    res = f.result()
                except Exception:
                    res = None
                if res and res[0] == "ok":
                    win = res
                    break
            if win:
                break
    finally:
        stop.set()
        for f in pending:
            f.cancel()
        ex.shutdown(wait=False)
    if win:
        return win
    with lock:
        if state["unauth"] is not None:
            return ("unauth", state["unauth"], None)
        if state["last"] is not None:
            return ("fail", state["last"], None)
    return ("fail", None, None)


def _h5_call(path, body=None, referer=None, timeout=8):
    """One web-BFF call -> the 'data' object, or None when it did not answer.

    Direct first; on the 403/406 datacenter-IP signature the endpoint family
    switches to the proxy pool for 30 minutes. Pool calls are hedged across
    up to 3 different exits so one dead/free proxy cannot stall the request.
    """
    t0 = time.time()
    limit = min(10.0, timeout + 2.0)
    fb_used = _sd_forced(path)
    fb = _h5_pick_mode() if fb_used else None
    plan = _h5_plan(fb) if fb else ["direct"]
    i, refreshed, pool_tries = 0, False, 0
    bad = (403, 406, 429, 500, 502, 503, 504)
    while i < len(plan) and time.time() - t0 <= limit:
        step = plan[i]
        i += 1
        tok = _h5_token(force=refreshed)
        refreshed = False
        if step == "pool":
            if pool_tries >= 2:
                continue
            pool_tries += 1
            remain = max(1.2, min(float(timeout), limit - (time.time() - t0)))
            kind, r, d = _h5_pool_burst(
                "POST" if body is not None else "GET", path, body, referer,
                tok, remain)
            if kind == "ok" and d is not None:
                return d.get("data") or {}
            if kind == "unauth" and not refreshed:
                refreshed = True
                pool_tries -= 1
                i -= 1
                continue
            if r is not None and getattr(r, "status_code", 0) >= 400:
                _H5_LAST.clear()
                _H5_LAST.update({"t": time.strftime("%H:%M:%S"),
                                 "s": r.status_code, "p": path[:70],
                                 "b": (getattr(r, "text", "") or "")[:50]})
            continue
        h = _h5_headers(referer)
        if tok:
            h["Authorization"] = "Bearer " + tok
        try:
            r = _h5_http("POST" if body is not None else "GET", path, h,
                         body, timeout, step)
        except requests.RequestException:
            if step == "direct" and not fb_used:
                fb = _h5_pick_mode()
                if fb:
                    fb_used = True
                    _sd_mark(path)
                    plan[i:i] = _h5_plan(fb)
                    continue
            return None
        code = r.status_code
        if step == "sd" and code >= 400:
            continue
        if code in (401, 403) and not refreshed:
            refreshed = True
            i -= 1                     # retry this step with a fresh token
            if code == 403 and step == "direct" and not fb_used:
                fb = _h5_pick_mode()
                if fb:
                    fb_used = True
                    _sd_mark(path)
                    plan[i:i] = _h5_plan(fb)
            continue
        if step == "direct" and code in bad and not fb_used:
            fb = _h5_pick_mode()
            if fb:
                fb_used = True
                _sd_mark(path)
                plan[i:i] = _h5_plan(fb)
                continue
        if code >= 400:
            _H5_LAST.clear()
            _H5_LAST.update({"t": time.strftime("%H:%M:%S"), "s": code,
                             "p": path[:70],
                             "b": (getattr(r, "text", "") or "")[:50]})
            return None
        try:
            d = r.json()
        except Exception:
            return None
        if int(d.get("code") or 0) != 0:
            return None
        return d.get("data") or {}
    return None


def _h5_search(keyword, subject_type=0):
    """Subject search. perPage 0 = the site's own full list. None = transport.

    subjectType 0 mixes in clips and music videos, and the ranking differs by
    region: on some hosts a plain "Bigg Boss" query answers only clips. A
    typed query (2 = series) is asked as well and the lists are merged.
    """
    key = (str(keyword or "").strip().lower(), int(subject_type or 0))
    if not key[0]:
        return None
    hit, val = _cache_get(_H5_SEARCH, key)
    if hit:
        return val
    qbody = {"keyword": keyword, "page": 1, "perPage": 0,
             "subjectType": int(subject_type or 0)}
    d = _h5_call("/wefeed-h5api-bff/subject/search", body=qbody, timeout=8)
    if d is None:
        return None
    items = d.get("items") or []
    if not items:                  # empty can be a geo/junk exit: retry once
        d2 = _h5_call("/wefeed-h5api-bff/subject/search", body=qbody, timeout=8)
        if d2:
            items = d2.get("items") or []
    _cache_put(_H5_SEARCH, key, items, 600)
    return items


def _h5_detail(detail_path):
    """One subject with its dub list (30 min)."""
    key = str(detail_path or "")
    if not key:
        return None
    hit, val = _cache_get(_H5_DETAIL, key)
    if hit:
        return val
    d = _h5_call("/wefeed-h5api-bff/detail?detailPath=" + quote(key), timeout=8)
    if d is None:
        return None
    subj = d.get("subject") or {}
    _cache_put(_H5_DETAIL, key, subj, 1800)
    return subj


def _h5_row(src):
    """One play row in our shape. A placeholder stamp (&t=1) is dropped:
    the CDN answers 426 for it and the card could never play."""
    url = str((src or {}).get("url") or "").strip()
    if not url.startswith("https://"):
        url = ""
    try:
        stamp = (parse_qs(urlparse(url).query).get("t") or [""])[0]
    except ValueError:
        stamp = ""
    if stamp.isdigit() and int(stamp) < 1700000000:
        url = ""
    try:
        duration = int(float((src or {}).get("duration") or 0))
    except (TypeError, ValueError):
        duration = 0
    if 0 < duration <= _DECOY_MAX_DUR:
        url = ""                       # 23 s advert clip, never a card
    return {"url": url,
            "resolutions": (src or {}).get("resolutions"),
            "codecName": (src or {}).get("codecName") or "",
            "size": (src or {}).get("size"),
            "duration": duration,
            "id": str((src or {}).get("id") or ""),
            "signCookie": (src or {}).get("signCookie") or "",
            "signHeaderKey": (src or {}).get("signHeaderKey") or ""}


def _h5_streams(sid, detail_path, se, ep):
    """Real playable MP4 files for one dub, best quality first (10 min)."""
    key = (str(sid), str(detail_path), int(se or 0), int(ep or 0))
    hit, val = _cache_get(_H5_PLAY, key)
    if hit:
        if not any(_ugc_url_dead(r.get("url") or "") for r in val):
            return val
    q = "subjectId=%s&se=%d&ep=%d&detailPath=%s" % (sid, se or 0, ep or 0, quote(detail_path))
    referer = "%s/play/%s" % (H5_SITE, detail_path)
    # The site's subject/play endpoint can stall for its full retry window on
    # a cold request, even when the download endpoint already has playable
    # files. Try download first: when signed MP4 rows are available there, this
    # avoids waiting through the play endpoint's retry window on first open.
    # Retain subject/play as a fallback for titles that expose streams only
    # there.
    d = _h5_call("/wefeed-h5api-bff/subject/download?" + q,
                 referer=referer, timeout=8)
    raw = (d or {}).get("downloads") or []
    if not raw:
        d2 = _h5_call("/wefeed-h5api-bff/subject/play?" + q,
                      referer=referer, timeout=8)
        if d is None and d2 is None:
            return None                 # transient: caller must retry later
        raw = (d2 or {}).get("streams") or []
    rows = [_h5_row(x) for x in raw]
    rows = [r for r in rows if r["url"]]
    rows.sort(key=lambda r: -quality_height(extract_quality(r.get("resolutions"))))
    rows = _cap_rows(rows)
    seen, out = set(), []
    for r in rows:                      # one row per quality, best first
        ql = extract_quality(r.get("resolutions"))
        if ql in seen:
            continue
        seen.add(ql)
        out.append(r)
    if out:
        _cache_put(_H5_PLAY, key, out, 600)
    return out


def _h5_play_headers(detail_path, row):
    """Headers the CDN needs. A movieboxonline.net Referer is the gate; the
    optional cookie / signed header travel along when the source sends them."""
    h = {"User-Agent": H5_UA, "Referer": "%s/play/%s" % (H5_SITE, detail_path),
         "Origin": H5_SITE, "Accept": "*/*"}
    if row.get("signCookie"):
        h["Cookie"] = row["signCookie"]
    if row.get("signHeaderKey"):
        h["X-Sign-Header"] = row["signHeaderKey"]
    return h


def _h5_card(row, sid, detail_path, language, subject_title, title, ctype, se,
             use_se, use_ep):
    """One Stremio card: the CDN URL itself plus the headers it needs."""
    url = str(row.get("url") or "")
    if not url.startswith("https://"):
        return None
    series = ctype == "series"
    quality = extract_quality(row.get("resolutions"))
    codec = _CODEC_LABEL.get(str(row.get("codecName") or "").lower(), "")
    source_type = extract_source_type(" ".join(
        [str(row.get("codecName") or ""), subject_title or "", title or ""]))
    season = ""
    if series:
        want = "S%d" % se if se else ""
        named = season_label(subject_title)
        season = (want if (want and named and not _season_covers(named, se))
                  else (named or want))
    name = display_name(subject_title or title, language, season)
    size = _fmt_size(row.get("size"))
    extras = []
    if codec:
        extras.append("Codec: " + codec)
    if size:
        extras.append("Size: " + size)
    card = {
        "name": name,
        "title": name,
        "description": build_description(language, quality, source_type, season,
                                         extras),
        "url": url,
        "behaviorHints": {
            "notWebReady": True,
            "isBingeable": series,
            "bingeGroup": "moviebox|%s|%s|%s" % (
                (stem_title(title) or title or "").lower(), language, quality),
            "proxyHeaders": {"request": _h5_play_headers(detail_path, row)},
        },
    }
    filename = stream_filename(name, quality, "mp4")
    if filename:
        card["behaviorHints"]["filename"] = filename
    card["_sort"] = (language_rank(language), -quality_height(quality),
                     quality or "", source_type or "")
    return card


def _h5_captions(sid, detail_path, se, ep, video_id):
    """Subtitle tracks of one entry from the web caption endpoint. The URLs
    are CloudFront-signed SRT files (they live about a week)."""
    key = (str(sid), int(se or 0), int(ep or 0))
    hit, val = _cache_get(_H5_SUBS, key)
    if hit:
        return val
    if not video_id:
        return []
    d = _h5_call("/wefeed-h5api-bff/subject/caption?format=MP4&id=%s&subjectId=%s"
                 "&detailPath=%s" % (video_id, sid, quote(detail_path)),
                 referer="%s/play/%s" % (H5_SITE, detail_path), timeout=7)
    caps = [{"lan": c.get("lan"), "url": c.get("url")}
            for c in ((d or {}).get("captions") or [])
            if c.get("lan") and c.get("url")]
    if caps:                       # never cache a transient empty answer
        _cache_put(_H5_SUBS, key, caps, 3600)
    return caps


def _vtt_from_url(url):
    """Signed SRT/VTT caption -> WebVTT text, cached. Only the source's own
    caption CDN may be read (it is not an open fetch)."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return None
    if not host.endswith("hakunaymatata.com") or not proxy_allowed(url):
        return None
    key = ("vtturl", url)
    hit, val = _cache_get(_VTT_CACHE, key)
    if hit:
        return val
    try:
        r = requests.get(url, headers={"User-Agent": H5_UA, "Referer": H5_SITE + "/"},
                         timeout=10)
        if r.status_code != 200 or not r.text.strip() or len(r.text) > 2_500_000:
            return None                                  # egress guard: text only
        text = r.text
        vtt = text if text.lstrip().startswith("WEBVTT") else _srt_to_vtt(text)
    except requests.RequestException:
        return None
    if len(_VTT_CACHE) > 240:
        _VTT_CACHE.clear()
    _cache_put(_VTT_CACHE, key, vtt, 6 * 3600)
    return vtt


class _H5Cards(list):
    """Card list that also says whether every language was collected."""
    complete = True


def _h5_build(ctype, imdb, se, ep, meta, deadline):
    """All language cards for one entry from the web API. None = the web
    path did not answer, so the caller may try the app API instead.

    Independence calls (searches, details, play rows) run in parallel: the
    old serial chain took 10+ round trips, so the first player request timed
    out with no cards and only the second or third open worked. A partial
    answer is marked complete=False so it is cached briefly and finished in
    the background, never hidden behind a 30-minute cache.
    """
    title = meta.get("name") or ""
    year = meta.get("year") or ""
    if not title:
        return None
    stype = 1 if ctype == "movie" else 2
    complete = True

    def _merged_lists(lists):
        seen, out = set(), []
        for lst in lists:
            for x in (lst or []):
                sid = str(x.get("subjectId") or "")
                if sid and sid not in seen:
                    seen.add(sid)
                    out.append(x)
        return out

    def _search_batch(specs):
        if not specs:
            return []
        with ThreadPoolExecutor(max_workers=min(10, len(specs))) as ex:
            return list(ex.map(lambda sp: _h5_search(sp[0], sp[1]), specs))

    # Base + language searches in ONE parallel wave. Language versions are
    # separate subjects ("MTV Roadies [Hindi]"), so they are still searched.
    lang_specs = []
    for word in ("Hindi", "English"):
        for query in ("%s [%s]" % (title, word), "%s %s" % (title, word)):
            lang_specs.append((query, 0))
            lang_specs.append((query, stype))
    batch = _search_batch([(title, 0), (title, stype)] + lang_specs)
    if all(x is None for x in batch):
        return None                 # transient egress failure
    if any(x is None for x in batch):
        complete = False
    items = _merged_lists(batch)
    matched = match_subjects(items, title, year, stype, season=se)
    if not matched:
        for alt in _alt_titles(ctype, meta.get("tmdb")):
            if not alt or clean_title(alt).lower() == clean_title(title).lower():
                continue
            alt_batch = _search_batch([(alt, 0), (alt, stype)])
            if all(x is None for x in alt_batch):
                continue
            alt_items = _merged_lists(alt_batch)
            alt_match = match_subjects(alt_items, title, year, stype, season=se)
            if alt_match:
                items, matched = alt_items, alt_match
                break
    if not items:
        return None
    if not matched:
        return None
    use_se = se if ctype == "series" else 0
    use_ep = ep if ctype == "series" else 0
    matched = matched[:8]
    ex = ThreadPoolExecutor(max_workers=12)
    detail_futs = []
    for item, _label in matched:
        dp = str(item.get("detailPath") or "")
        detail_futs.append(ex.submit(_h5_detail, dp) if dp else None)
    entries, seen = [], set()
    # A title can have separate subjects for the original, Hindi/English
    # dubs, and season ranges.  Keep enough exact matches to collect every
    # playable version; entries are deduplicated below by dub subject id.
    for (item, label), dfut in zip(matched, detail_futs):
        sid = str(item.get("subjectId") or "")
        dp = str(item.get("detailPath") or "")
        if not sid or not dp:
            continue
        subj_title = item.get("title") or title
        detail = None
        if dfut is not None:
            try:
                detail = dfut.result(timeout=max(0.1, deadline - time.time()))
            except Exception:
                detail = None
            if detail is None:
                complete = False
        dubs = [d for d in ((detail or {}).get("dubs") or [])
                if int(d.get("type") or 0) == 0 and d.get("subjectId")
                and d.get("detailPath")]
        if not dubs:
            dubs = [{"subjectId": sid, "lanName": label, "detailPath": dp}]
        for d in dubs:
            dsid = str(d.get("subjectId") or "")
            ddp = str(d.get("detailPath") or "")
            if not dsid or not ddp or dsid in seen:
                continue
            seen.add(dsid)
            lab = re.sub(r"\s*(dub|audio)\s*$", "",
                         str(d.get("lanName") or ""), flags=re.I).strip()
            lang = (canonical_language(lab) or canonical_language(label)
                    or _language_of(lab, subj_title))
            # A language may exist in two subjects (Bigg Boss lists S13-S20
            # and S1-S19): keep both and let the one with the episode win.
            entries.append((lang, dsid, ddp, subj_title))
    if not entries:
        ex.shutdown(wait=False)
        return None
    entries.sort(key=lambda e: language_rank(e[0]))
    entries = entries[:20]
    ex2 = ThreadPoolExecutor(max_workers=max(12, len(entries)))
    # each variant's own detail title is its honest season range (the Hindi
    # subject says S1-S4 while the Original says S1-S6), fetched alongside
    det_futs = {dsid: ex2.submit(_h5_detail, ddp) for _l, dsid, ddp, _t in entries}
    futures = {ex2.submit(_h5_streams, sid, dp, use_se, use_ep):
               (lang, sid, dp, stitle)
               for lang, sid, dp, stitle in entries}
    got = []
    pending = set(futures)
    while pending:
        left = deadline - time.time()
        if left <= 0.25:
            complete = False
            break
        done, pending = wait(pending, timeout=left, return_when=FIRST_COMPLETED)
        if not done:
            complete = False
            break
        for fut in done:
            ent = futures[fut]
            try:
                streams = fut.result()
            except Exception:
                complete = False
                continue
            if streams is None:        # transient play failure: retry later
                complete = False
            elif streams:
                got.append((ent, streams))
    if pending:
        complete = False
    ex.shutdown(wait=False)
    ex2.shutdown(wait=False)
    if not got:
        if not complete:
            res = _H5Cards()
            res.complete = False
            return res
        return None
    cards, seen_cards, seen_lang_q = [], set(), set()
    for (lang, sid, dp, stitle), streams in got:
        try:
            own = det_futs[sid].result(timeout=max(0.05, min(1.0, deadline - time.time()))) or {}
            stitle = own.get("title") or stitle
        except Exception:
            pass
        h264 = [r for r in streams if _is_h264(r)]
        usable = h264 or streams
        row = max(usable, key=lambda r: quality_height(
            extract_quality(r.get("resolutions"))))
        # One card per language: its best available quality (already capped
        # at 1080p by _h5_streams).
        card = _h5_card(row, sid, dp, lang, stitle, title, ctype, se,
                        use_se, use_ep)
        if not card:
            continue
        lq = (lang, extract_quality(row.get("resolutions")))
        if lq in seen_lang_q:          # one card per language and quality
            continue
        seen_lang_q.add(lq)
        ckey = (card["name"], card["description"])
        if ckey in seen_cards:
            continue
        seen_cards.add(ckey)
        cards.append(card)
    if not cards:
        if not complete:
            res = _H5Cards()
            res.complete = False
            return res
        return None
    # subtitles: the ORIGINAL variant carries the full track set; dub variants
    # share it, so one caption call serves every card. Fetch with the cards,
    # but never block the player answer for more than a moment.
    cap_fut, cap_ex = None, None
    try:
        sub_ent = next((g for g in got if g[0][0] == "Original"), got[0])
        vid = (sub_ent[1][0] or {}).get("id")
        if vid:
            cap_ex = ThreadPoolExecutor(max_workers=1)
            cap_fut = cap_ex.submit(_h5_captions, sub_ent[0][1], sub_ent[0][2],
                                    use_se, use_ep, vid)
    except Exception:
        pass
    cards.sort(key=stream_sort_key)
    for card in cards:
        card.pop("_sort", None)
    if cap_fut is not None:
        try:
            caps = cap_fut.result(timeout=max(0.1, min(2.0, deadline - time.time())))
        except Exception:
            caps = []
        cap_ex.shutdown(wait=False)
        try:
            shared = [{"url": "/subvtt/%s/%s.vtt" % (
                           base64.urlsafe_b64encode(c["url"].encode()).decode().rstrip("="),
                           c["lan"]),
                       "lang": _LANG3.get(c["lan"], c["lan"]),
                       "id": "mbx-%s" % c["lan"]}
                      for c in caps]
            if shared:
                for card in cards:
                    card["subtitles"] = shared
        except Exception:
            pass
    res = _H5Cards(cards)
    res.complete = complete
    return res


def build_streams(ctype, imdb, se, ep, _prewarm_next=True, _force=False,
                  _budget=12.0):
    key = (ctype, imdb, se, ep)
    # v1.7.6 player budget: Stremio drops an addon answer after about ten
    # seconds. On a blocked host every platform call rides a slow proxy exit,
    # so the full chain (search -> dubs -> play-info xN) took 26-36s and the
    # user saw no streams at all. The base card is resolved first; dub cards
    # fill the time that is left, and work that runs late still caches itself
    # in the background for the next open.
    t_start = time.time()
    deadline = t_start + _budget
    _PHASE.clear()
    _t_prev = [t_start]

    def _phase(name):
        now = time.time()
        _PHASE[name] = int((now - _t_prev[0]) * 1000)
        _PHASE["total"] = int((now - t_start) * 1000)
        _t_prev[0] = now
    hit, val = _cache_get(_STREAM_CACHE, key) if not _force else (False, None)
    if hit:
        return {"streams": val}
    if _force:
        pass                       # background completion: ignore stale
    elif not _prewarm_next:        # background rebuild (SWR / prewarm path)
        _STREAM_STALE.pop(key, None)
    else:                          # stale-while-revalidate: instant answer,
        stale = _STREAM_STALE.get(key)     # refreshed behind the curtain
        if stale and stale[0] > time.time() and stale[1]:
            with _REFRESH_LOCK:
                if key not in _STREAM_REFRESHING:
                    _STREAM_REFRESHING.add(key)
                    threading.Thread(target=_bg_refresh, daemon=True,
                                     args=(ctype, imdb, se, ep, key)).start()
            return {"streams": stale[1]}
    meta = _meta_any(ctype, imdb)
    if not meta:
        return {"streams": [], "message": "no metadata"}
    _phase("meta")
    title, year = meta["name"], meta["year"]
    # Web API first: direct MP4 files for every dub and season. It answers
    # fast, needs no proxy and carries H.264 copies of HEVC-only titles.
    try:
        h5_cards = _h5_build(ctype, imdb, se, ep, meta, deadline)
    except Exception:
        h5_cards = None
    if h5_cards is not None:
        h5_complete = getattr(h5_cards, "complete", True)
        if h5_cards:
            # Partial answers (a slow language / one failed play call) must
            # not hide languages for the full 30-minute cache: keep them for
            # a minute and finish the rest behind the curtain.
            _cache_put(_STREAM_CACHE, key, h5_cards,
                       _H5_CARD_TTL if h5_complete else 60)
            _STREAM_STALE.pop(key, None)  # signed links: never serve old copy
            if not h5_complete and not _force:
                threading.Thread(target=_finish_cards, daemon=True,
                                 args=(ctype, imdb, se, ep, key)).start()
            _phase("h5")
            if _prewarm_next and ctype == "series":
                threading.Thread(target=_safe_build, daemon=True,
                                 args=(ctype, imdb, se, ep + 1)).start()
            return {"streams": h5_cards}
        if not h5_complete:
            # Web API reachable but every play call ran out of time: finish
            # with a long budget in the background for the next open.
            if not _force:
                threading.Thread(target=_finish_cards, daemon=True,
                                 args=(ctype, imdb, se, ep, key)).start()
            return {"streams": [], "message": "loading — try again"}
    stype = 1 if ctype == "movie" else 2
    subs = _cached_search(title, stype)
    if subs is None:
        # transient egress failure — NOT cached; the player may retry at once.
        # Also finish this title in the background so the next open works.
        threading.Thread(target=_finish_cards, daemon=True,
                         args=(ctype, imdb, se, ep, key)).start()
        return {"streams": [], "message": "platform busy — try again"}
    matched = match_subjects(subs, title, year, stype, season=se) if subs else []
    if not matched:
        # v1.7.2 localised-name rescue: IMDb/cinemeta and the platform often
        # use different English names for the same show. Retry the platform
        # search with TMDB alternative titles and fuzzy-match the answers.
        for alt in _alt_titles(ctype, meta.get("tmdb")):
            if not alt or clean_title(alt).lower() == clean_title(title).lower():
                continue
            alt_subs = _cached_search(alt, stype)
            if not alt_subs:
                continue
            matched = _fuzzy_match(alt_subs, alt, year, stype)
            if matched:
                break
    if not subs and not matched:
        _cache_put(_STREAM_CACHE, key, [], 600)
        return {"streams": [], "message": "not in platform catalog"}
    _phase("search")
    if not matched:
        _cache_put(_STREAM_CACHE, key, [], 600)
        return {"streams": [], "message": "no matching subject"}
    # Dub lists for the top matches = BONUS cards. Wait only while 5s stays
    # reserved for the base card, then carry on; the call finishes in the
    # background and caches its answer for the next open.
    ex = ThreadPoolExecutor(max_workers=10)
    dub_lists = []
    dub_left = min(4.0, deadline - time.time() - 5.0)
    if dub_left > 0.2:
        try:
            dub_futs = [ex.submit(_cached_dubs, str(m[0].get("subjectId")))
                        for m in matched[:2]]
            for f in dub_futs:
                left = min(dub_left, deadline - time.time() - 5.0)
                if left <= 0.2:
                    break
                try:
                    dub_lists.append(f.result(timeout=left))
                except Exception:
                    break
        except Exception:
            pass
    # One entry per subject id (a subject can also list itself as a dub). The
    # subject title travels with it: its [Hindi] tag and S1-S4 range are what
    # the MovieBox naming shows.
    entries, seen = [], set()
    for s, label in matched:
        sid = str(s.get("subjectId"))
        if sid not in seen:
            seen.add(sid)
            entries.append((sid, label, s.get("title") or ""))
    for dubs in dub_lists:
        if not dubs:                # None (transient) or [] — nothing to add
            continue
        for d in dubs[:10]:
            dsid = str(d.get("subjectId"))
            if not dsid or dsid in seen:
                continue
            nm = (d.get("lanName") or "").replace(" dub", "").replace(" Audio", "").strip()
            nm = _pretty_label(nm)
            seen.add(dsid)
            entries.append((dsid, nm, d.get("title") or ""))
    entries = entries[:12]
    _phase("dubs")

    def _title_caps():
        """ONE caption fetch for the whole title (dubs share the same set;
        sub URLs embed the source sid and resolve on /sub/). Tries at most
        two sids. Runs concurrently with the card resolution below."""
        caps, src_sid = [], None
        for sid, _label, _title in entries[:2]:
            rid = None
            srcs = _ugc_sources(sid, 0, 0)
            if srcs:
                rid = srcs[0].get("id")
            if not rid:
                pi = _cached_play(sid, se if ctype == "series" else None,
                                  ep if ctype == "series" else None)
                pl = (pi.get("streams") or [None])[0] if pi else None
                rid = (pl or {}).get("id")
            if not rid:
                continue
            try:
                caps = fetch_captions(sid, rid) or []
            except Exception:
                caps = []
            if caps:
                src_sid = sid
            if len(caps) >= 2:
                break
        return src_sid, caps

    # resolve every dub in parallel (play-info only — no per-dub caption
    # round trips any more), while the shared captions are fetched once.
    # Both stop at the player deadline; late cards still cache themselves.
    cap_fut = ex.submit(_title_caps)
    res_futs = [ex.submit(_resolve_entry, p, se, ep, ctype, title, year, [])
                for p in entries]
    results = []
    for f in res_futs:
        left = deadline - time.time()
        if left <= 0.2:
            break
        try:
            results.append(f.result(timeout=left))
        except Exception:
            break
    if not results and res_futs:
        # A matched title must never answer with an empty list: give the base
        # card a few extra seconds instead of nothing the player discards.
        try:
            results.append(res_futs[0].result(timeout=8))
        except Exception:
            pass
    try:
        cap_sid, caps = cap_fut.result(timeout=max(0.2, deadline - time.time()))
    except Exception:
        cap_sid, caps = None, []
    ex.shutdown(wait=False)
    _phase("resolve")
    streams = [c for r in results if r for c in r]
    # Task 2 sorting: language priority first, then the best quality. One card
    # per language version, and no duplicate card for the same version.
    streams.sort(key=stream_sort_key)
    uniq, seen_cards = [], set()
    for card in streams:
        key_card = (card.get("name"), card.get("url"))
        if key_card not in seen_cards:
            seen_cards.add(key_card)
            uniq.append(card)
    streams = uniq
    # One card per language version: the same language can appear twice (two
    # source subjects, two codecs) and the list is already best-quality first.
    # One card per language VERSION: the same name may appear twice when the
    # version has both an HEVC and an H.264 copy (different description).
    by_name, final = {}, []
    for card in streams:
        key_name = (card.get("name"), card.get("description"))
        if key_name in by_name:
            continue
        by_name[key_name] = True
        final.append(card)
    streams = final
    for card in streams:
        card.pop("_sort", None)
    # attach the shared subtitle set to every card (URLs carry the SOURCE
    # sid, so they resolve fine on the /sub/ route)
    if caps and cap_sid:
        use_se, use_ep = (se, ep) if ctype == "series" else (0, 0)
        shared = [{"url": "/sub/%s/%d/%d/%s.vtt" % (cap_sid, use_se, use_ep, c.get("lan")),
                   "lang": _LANG3.get(c.get("lan"), c.get("lan")),
                   "id": "mbx-%s" % c.get("lan")}
                  for c in caps if c.get("lan")]
        if shared:
            for s in streams:
                s["subtitles"] = shared
    if not streams:
        # matched, but every source call ran out of time: say so, cache
        # NOTHING, and finish it in the background for the next open
        threading.Thread(target=_finish_cards, daemon=True,
                         args=(ctype, imdb, se, ep, key)).start()
        return {"streams": [], "message": "platform busy — try again"}
    if streams:
        # A list cut by the player deadline is PARTIAL: cache it briefly and
        # finish it in the background, then cache the full language list for
        # the long TTL. Otherwise one slow open hides languages for hours.
        complete = len(results) >= len(entries)
        _cache_put(_STREAM_CACHE, key, streams,
                   _STREAM_CACHE_TTL if complete else 120)
        _STREAM_STALE[key] = (time.time() + _STREAM_STALE_TTL, streams)
        if not complete:
            threading.Thread(target=_finish_cards, daemon=True,
                             args=(ctype, imdb, se, ep, key)).start()
        if _prewarm_next and ctype == "series":
            # background-warm the next episode so binge navigation is instant
            threading.Thread(target=_safe_build, daemon=True,
                             args=(ctype, imdb, se, ep + 1)).start()
        if _prewarm_next:
            # background-warm play-info + MPD so the first PLAY click is instant
            _spawn_warm(entries, se, ep, ctype)
    return {"streams": streams}

_WARM_TS = [0.0]                  # last prewarm batch (module-level, mutable)

def _spawn_warm(entries, se, ep, ctype):
    """Background prewarm of the next episode — heavily throttled: one batch
    per 10 minutes and never while the platform breaker is open (prewarm is
    the biggest source of platform call volume on a busy instance)."""
    if not _plat_ok():
        return
    if _sd_forced("/wefeed-mobile-bff/subject-api/search/v2") and (_pool_all() or _SCRAPEDO_TOKEN or _PLAT_PROXIES):
        return  # credit conservation: no prefetch while ANY proxy egress is active
    now = time.time()
    if now - _WARM_TS[0] < 600:
        return
    _WARM_TS[0] = now
    def _w():
        for sid, _label, _title in entries[:8]:
            if not _plat_ok():
                return
            try:
                _warm_one(sid, se, ep, ctype)
            except Exception:
                pass
    threading.Thread(target=_w, daemon=True).start()

def _warm_one(sid, se, ep, ctype):
    """Prefetch play-info + MPD for one card (no playlists built)."""
    pi = _cached_play(sid, se if ctype == "series" else None,
                      ep if ctype == "series" else None)
    pl = (pi.get("streams") or [None])[0] if pi else None
    ck = (pl or {}).get("signCookie") or ""
    if not ck:
        return
    cf = _cf_parts(ck)
    pol = (cf or {}).get("CloudFront-Policy")
    dash = _dash_base(pol) if pol else None
    if dash:
        get_mpd_info(dash, ck)

def _safe_build(ctype, imdb, se, ep):
    try:
        build_streams(ctype, imdb, se, ep, _prewarm_next=False)
    except Exception:
        pass

def _finish_cards(ctype, imdb, se, ep, key):
    """Background completion of a partial list: no player deadline, so every
    dub language gets its card, and the full list replaces the cache."""
    with _REFRESH_LOCK:
        if key in _STREAM_REFRESHING or len(_STREAM_REFRESHING) >= 3:
            return                 # at most three background completions
        _STREAM_REFRESHING.add(key)
    try:
        build_streams(ctype, imdb, se, ep, _prewarm_next=False,
                      _force=True, _budget=90.0)
    except Exception:
        pass
    finally:
        with _REFRESH_LOCK:
            _STREAM_REFRESHING.discard(key)

def _bg_refresh(ctype, imdb, se, ep, key):
    """Background SWR rebuild; always releases the in-flight marker."""
    try:
        _safe_build(ctype, imdb, se, ep)
    finally:
        with _REFRESH_LOCK:
            _STREAM_REFRESHING.discard(key)

# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

MANIFEST = {
    "id": "community.moviebox.stremio",
    "version": VERSION,
    "name": "MovieBox",
    "description": ("MovieBox (movieboxonline.net) streams in Stremio, with "
                    "direct CDN playback."),
    "types": ["movie", "series"],
    "idPrefixes": ["tt"],
    "logo": "/logo.png",
    "behaviorHints": {"configurable": False},
    # BeamUp's manifest linter requires catalogs to be declared explicitly.
    # An empty array keeps this addon streams-only and adds nothing to Discover.
    "catalogs": [],
    "resources": ["stream"],
}

# --------------------------------------------------------------------------
# 10. landing page — install / usage
# --------------------------------------------------------------------------
_LANDING_HTML = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MovieBox — Stremio Addon</title>
<style>
  *{margin:0;padding:0;box-sizing:border-box}
  body{font-family:'Segoe UI',system-ui,-apple-system,Roboto,Arial,sans-serif;
       background:#0b0e14;color:#e8eaf0;min-height:100vh}
  .wrap{max-width:880px;margin:0 auto;padding:48px 20px 64px}
  header{text-align:center;margin-bottom:36px}
  .logo{width:96px;height:96px;border-radius:22px;box-shadow:0 8px 32px rgba(255,60,90,.35)}
  h1{font-size:34px;letter-spacing:4px;margin-top:16px;font-weight:800}
  h1 span{background:linear-gradient(90deg,#ff3c5a,#ff9a3c);-webkit-background-clip:text;
          background-clip:text;color:transparent}
  .tag{color:#9aa3b2;margin-top:8px;font-size:15px}
  .install{display:inline-block;margin-top:26px;padding:15px 42px;border-radius:12px;
           background:linear-gradient(90deg,#7b2ff7,#ff3c5a);color:#fff;font-size:18px;
           font-weight:700;text-decoration:none;box-shadow:0 6px 24px rgba(123,47,247,.45);
           transition:transform .15s}
  .install:hover{transform:translateY(-2px)}
  .note{color:#7c8596;font-size:13px;margin-top:12px}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px;margin-top:40px}
  .card{background:#141925;border:1px solid #232b3d;border-radius:14px;padding:20px}
  .card h3{font-size:16px;margin-bottom:8px;color:#ffb03c}
  .card p{font-size:14px;color:#aab3c2;line-height:1.55}
  .b{color:#5dd3ff;font-weight:600}
  .steps{margin-top:40px;background:#141925;border:1px solid #232b3d;border-radius:14px;padding:24px}
  .steps h2{font-size:18px;margin-bottom:14px}
  .steps ol{margin-left:20px;color:#aab3c2;font-size:14px;line-height:2}
  .warn{margin-top:18px;padding:12px 16px;border-left:3px solid #ffb03c;background:#1a1f2e;
        border-radius:0 8px 8px 0;font-size:13px;color:#c8b48a}
  footer{margin-top:44px;text-align:center;color:#5c6675;font-size:13px;line-height:2}
  footer a{color:#5dd3ff;text-decoration:none}
</style></head><body><div class="wrap">
<header>
  <img class="logo" src="/logo.png" alt="MovieBox"
       onerror="this.style.display='none'">
  <h1>MOVIE <span>BOX</span></h1>
  <div class="tag">movieboxonline.net &mdash; streams for Stremio<br>
  with direct CDN playback and language-tagged cards</div>
  <a class="install" id="install" href="#">⬇ Install in Stremio</a>
  <div class="note">works on Stremio desktop, Android, Android TV &amp; Firestick</div>
</header>

<div class="grid">
  <div class="card"><h3>🎯 Streams only</h3>
    <p>No catalogs. Open any title you already have in Stremio and MovieBox
    adds its stream cards.</p></div>
  <div class="card"><h3>⚡ Direct CDN</h3>
    <p>Every stream card carries the original signed CDN URL. Video bytes go
    straight from the CDN to your player, not through this server.</p></div>
  <div class="card"><h3>🗣 Language Tags</h3>
    <p>Streams are named <span class="b">Title [Hindi]</span> and described
    with language, quality and source type when the site provides them.</p></div>
</div>

<div class="steps">
  <h2>How to install</h2>
  <ol>
    <li>Click the <b style="color:#fff">Install in Stremio</b> button above.</li>
    <li>Stremio opens &rarr; press <b style="color:#fff">Install</b>.</li>
    <li>Open any movie or series you already have &mdash; MovieBox streams
        appear as <b style="color:#fff">Title [Hindi]</b> with quality details.</li>
  </ol>
  <div class="warn">⚠ Streams are <b>HEVC / H.265</b>. Plays perfectly on Stremio
  desktop, Android &amp; Android TV — but some browsers (e.g. Firefox) can't decode HEVC.</div>
</div>

<footer>
  v__VERSION__ &middot; <a href="/manifest.json">manifest.json</a> &middot;
  <a href="/health">health</a> &middot; direct CDN playback (proxy only with STREAM_PROXY=on)
  <br>Made for personal use. All content belongs to the original platform.
</footer>
</div>
<script>
  (function(){
    var h = location.host;
    var a = document.getElementById('install');
    a.href = 'stremio://' + (h || 'moviebox-addon.onrender.com') + '/manifest.json';
  })();
</script>
</body></html>"""

# --------------------------------------------------------------------------
# 11. http server — routes, gzip, CORS, cache headers
# --------------------------------------------------------------------------
_REQLOG = []          # v1.6.11: last ~300 served requests (player diagnostics)

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MovieBox/" + VERSION

    def log_message(self, fmt, *args):
        print("[%s] %s" % (time.strftime("%H:%M:%S"), fmt % args), flush=True)

    def _log_req(self, code, nbytes):
        """Record served requests so player-side playback failures can be
        diagnosed from the outside (/debug/reqlog)."""
        try:
            p = (self.path or "")[:160]
            if not p.startswith(("/health", "/debug")):
                _REQLOG.append({"t": time.strftime("%H:%M:%S"), "path": p,
                                "code": code, "ms": int((time.time() - getattr(self, "_t0", time.time())) * 1000),
                                "ua": (self.headers.get("User-Agent") or "")[:70],
                                "bytes": nbytes})
                if len(_REQLOG) > 400:
                    del _REQLOG[:200]
        except Exception:
            pass

    def _send(self, code, body, ctype="application/json", extra=None):
        """Text-only responses; gzip when the client allows (keeps Render's
        free-plan egress tiny: playlists/subs/manifests shrink ~5-10x)."""
        if isinstance(body, str):
            body = body.encode()
        self._log_req(code, len(body))
        if len(body) > 512 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            buf = io.BytesIO()
            with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
                gz.write(body)
            packed = buf.getvalue()
            if len(packed) < len(body):
                body = packed
                extra = dict(extra or {})
                extra["Content-Encoding"] = "gzip"
                extra["Vary"] = "Accept-Encoding"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        if ctype.startswith("text/vtt"):
            cache = "public, max-age=3600"          # subs are immutable
        elif ctype == "application/json":
            cache = "no-store"                      # fresh stream results
        else:
            cache = "public, max-age=300"           # playlists / manifests
        self.send_header("Cache-Control", cache)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location):
        self._log_req(302, 0)
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _proxy_media(self, token, head_only=False):
        """Byte-stream proxy for CDNs that refuse a normal player request.
        STREAM_PROXY=auto (default) sends only those files here.

        Forwards the client's Range header upstream, keeps 206 Partial
        Content, Content-Length / Range headers and the redirect chain, and
        streams the bytes in small chunks instead of buffering the video.
        """
        raw = token + "=" * ((4 - len(token) % 4) % 4)
        try:
            text = base64.urlsafe_b64decode(raw).decode()
        except Exception:
            return self._send(400, json.dumps({"error": "bad proxy token"}))
        sid, use_se, use_ep = None, 0, 0
        if text.startswith("{"):
            try:
                info = json.loads(text)
                target = str(info.get("u") or "")
                sid = info.get("s")
                use_se = int(info.get("se") or 0)
                use_ep = int(info.get("ep") or 0)
            except Exception:
                return self._send(400, json.dumps({"error": "bad proxy token"}))
        else:
            target = text
        if not proxy_allowed(target):
            return self._send(403, json.dumps({"error": "host not allowed"}))
        # bcdn.hakunaymatata.com answers 428 to browser UAs and 429 to the
        # site's Referer/Origin, so the app UA goes out and those two only
        # when the CDN really needs them.
        try:
            host = (urlparse(target).hostname or "").lower()
        except ValueError:
            host = ""
        headers = {"Accept-Encoding": "identity"}
        headers.update(cdn_request_headers(target))
        if host.endswith("aoneroom.com"):
            headers["Referer"] = CDN_HEADERS["Referer"]
            headers["Origin"] = CDN_HEADERS["Origin"]
        if self.headers.get("Range"):
            headers["Range"] = self.headers.get("Range")
        def _open(url):
            if head_only:
                return requests.head(url, headers=headers, allow_redirects=True,
                                     timeout=(10, 60))
            return requests.get(url, headers=headers, stream=True,
                                allow_redirects=True, timeout=(10, 120))

        try:
            upstream = _open(target)
            if upstream.status_code in (401, 403, 410) and sid:
                # The signed URL expired while the player held it: mint a new
                # one for the same episode and continue without an error.
                fresh = _fresh_source_url(sid, use_se, use_ep, target)
                if fresh:
                    upstream.close()
                    target = fresh
                    upstream = _open(target)
        except requests.RequestException:
            return self._send(502, json.dumps({"error": "upstream unreachable"}))
        try:
            if upstream.status_code >= 400:
                code = 416 if upstream.status_code == 416 else (
                    404 if upstream.status_code in (404, 410) else 502)
                return self._send(code, json.dumps(
                    {"error": "upstream %d" % upstream.status_code}))
            self._log_req(upstream.status_code, 0)
            self.send_response(upstream.status_code)      # 200 or 206
            self.send_header("Content-Type", upstream.headers.get("Content-Type")
                             or "application/octet-stream")
            for name in ("Content-Length", "Content-Range", "Accept-Ranges",
                         "Content-Encoding", "ETag", "Last-Modified"):
                value = upstream.headers.get(name)
                if value:
                    self.send_header(name, value)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Range")
            self.send_header("Access-Control-Expose-Headers",
                             "Content-Length, Content-Range, Accept-Ranges")
            self.send_header("Cache-Control", "no-store")
            if head_only:
                self.end_headers()
                return
            if not upstream.headers.get("Content-Length"):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            for chunk in upstream.iter_content(64 * 1024):
                if chunk:
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            upstream.close()

    def _host_base(self):
        # BeamUp/Render run behind a reverse proxy. Prefer the configured
        # public URL so the internal container port (for example :7000) never
        # leaks into manifest, stream, or subtitle URLs.
        if PUBLIC_URL:
            base = PUBLIC_URL
        else:
            forwarded_host = self.headers.get("X-Forwarded-Host", "")
            host = (forwarded_host or self.headers.get("Host") or
                    ("127.0.0.1:%d" % PORT)).split(",")[0].strip()
            forwarded_proto = self.headers.get("X-Forwarded-Proto", "")
            if forwarded_proto:
                scheme = forwarded_proto.split(",")[0].strip()
            else:
                scheme = "https" if any(x in host for x in
                                         ("onrender.com", ".com", ".app",
                                          ".dev", ".io")) else "http"
            base = "%s://%s" % (scheme, host)
        try:
            _note_public_base(base)
        except Exception:
            pass
        return base.rstrip("/")

    def do_OPTIONS(self):
        """CORS preflight, so a browser player may send Range."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Range, Accept-Encoding")
        self.send_header("Access-Control-Expose-Headers",
                         "Content-Length, Content-Range, Accept-Ranges")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        """Players often probe a media URL with HEAD before they play it."""
        self._t0 = time.time()
        m = re.match(r"^/proxy/([A-Za-z0-9_\-=]+)$",
                     unquote(urlparse(self.path).path))
        if m:
            return self._proxy_media(m.group(1), head_only=True)
        return self._send(404, "")

    def do_GET(self):
        self._t0 = time.time()
        try:
            self._route()
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self._send(500, json.dumps({"error": str(e)}))
            except Exception:
                pass

    def _route(self):
        u = urlparse(self.path)
        # Some Stremio clients percent-encode the ':' in series ids
        # (tt123:1:1 -> tt123%3A1%3A1) — decode before routing, otherwise
        # EVERY series stream request 404s while movies work fine.
        path, q = unquote(u.path), parse_qs(u.query)

        if path == "/health":
            return self._send(200, json.dumps({
                "ok": True, "version": VERSION, "brand": BRAND,
                "uptime_s": int(time.time() - START),
                "keepalive": bool(PUBLIC_URL or _KEEPALIVE_URL),
                "keepalive_url": PUBLIC_URL or _KEEPALIVE_URL,
                "auth_token": bool(_AUTH_TOKEN),
                "platform_circuit": ("closed" if _plat_ok() else "open"),
                "platform_circuit_s": max(0, int(_PLAT_CB_UNTIL - time.time())),
                "platform_proxy": bool(_PLAT_PROXIES),
                "free_pool": len(_pool_all()),
                "free_pool_healthy": len(_pool_healthy()),
                "free_pool_enabled": _FREE_POOL_ON[0],
                "free_pool_last": dict(_FREE_POOL_INFO),
                "h5_pool": sum(1 for u in _H5_POOL[0]
                               if _POOL_BAD.get(u, 0.0) <= time.time()),
                "h5_proxy": bool(_H5_PROXY[0] and
                                 _POOL_BAD.get(_H5_PROXY[0], 0.0) <= time.time()),
                "pool_check": dict(_POOL_CHECK_INFO),
                "last_platform_error": dict(_PLAT_LAST),
                "scrape_do": bool(_SCRAPEDO_TOKEN),
                "scrape_do_credits": _SD_CREDITS[0],
                "video_proxy": STREAM_PROXY_ON,
                "stream_proxy": ("on" if STREAM_PROXY_ON else
                                 ("auto" if STREAM_PROXY_AUTO else "off")),
                "egress": ("header-gated CDNs via /proxy" if STREAM_PROXY_AUTO
                           else "direct source URLs"),
                "segment_routing": ("byte stream via /proxy" if STREAM_PROXY_ON
                                    else ("only CDNs that reject players"
                                          if STREAM_PROXY_AUTO
                                          else "direct to the source CDN")),
            }))

        if path == "/":
            html = _LANDING_HTML.replace("__VERSION__", VERSION)
            return self._send(200, html, "text/html; charset=utf-8")

        if path == "/manifest.json":
            m = dict(MANIFEST)
            m["logo"] = self._host_base() + "/logo.png"
            return self._send(200, json.dumps(m))

        if path == "/logo.png":
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png"), "rb") as f:
                    return self._send(200, f.read(), "image/png")
            except Exception:
                return self._send(404, "no logo", "text/plain")

        m = re.match(r"^/proxy/([A-Za-z0-9_\-=]+)$", path)
        if m:
            return self._proxy_media(m.group(1))

        if path == "/debug/reqlog":
            k = (q.get("k") or [""])[0] if q else ""
            if k != "mbx-dbg-7f3a":
                return self._send(404, json.dumps({"error": "not found"}))
            return self._send(200, json.dumps({"version": VERSION,
                                               "free_pool": len(_FREE_POOL[0]),
                                               "entries": _REQLOG[-120:]}))

        if path == "/debug/h5":
            k = (q.get("k") or [""])[0] if q else ""
            if k != "mbx-dbg-7f3a":
                return self._send(404, json.dumps({"error": "not found"}))
            kw = (q.get("q") or ["Attack on Titan"])[0]
            st = int((q.get("t") or ["0"])[0] or 0)
            t0 = time.time()
            items = _h5_search(kw, st)
            out = {"version": VERSION, "q": kw, "t": st, "items": len(items or []),
                   "ms": int((time.time() - t0) * 1000),
                   "last_web_error": dict(_H5_LAST),
                   "titles": [i.get("title") for i in (items or [])[:5]]}
            if items:
                it = items[0]
                det = _h5_detail(it.get("detailPath")) or {}
                out["detail_title"] = det.get("title")
                out["dubs"] = len(det.get("dubs") or [])
                st = _h5_streams(it.get("subjectId"), it.get("detailPath"),
                                 1 if it.get("subjectType") == 2 else 0,
                                 1 if it.get("subjectType") == 2 else 0)
                out["streams"] = len(st)
            return self._send(200, json.dumps(out))

        if path == "/debug/ping":
            k = (q.get("k") or [""])[0] if q else ""
            if k != "mbx-dbg-7f3a":
                return self._send(404, json.dumps({"error": "not found"}))
            out = {"version": VERSION, "token": bool(_AUTH_TOKEN),
                   "token_head": (_AUTH_TOKEN or "")[:16]}
            # per-host tab-operating: status + x-user presence (with & without XFF)
            hosts = []
            for base in API_HOSTS:
                for xff in (False, True):
                    url = base + "/wefeed-mobile-bff/tab-operating?page=1&tabId=0&version="
                    ts = int(time.time() * 1000)
                    hd = {"User-Agent": UA_APP, "Accept": "application/json",
                          "Content-Type": "application/json",
                          "X-Client-Token": _x_client_token(ts),
                          "x-tr-signature": _x_tr_signature("GET", url, None, ts),
                          "X-Client-Info": json.dumps(_client_info()),
                          "X-Client-Status": "0", "X-M-Version": "11.7.0"}
                    if xff:
                        hd["X-Forwarded-For"] = "103.241.224.%d" % random.randint(1, 254)
                    try:
                        r = requests.get(url, headers=hd, timeout=8)
                        hosts.append({"h": base.split("//")[1][:14], "xff": xff,
                                      "s": r.status_code,
                                      "tok": bool(r.headers.get("x-user")),
                                      "b": r.text[:40]})
                    except Exception as e:
                        hosts.append({"h": base.split("//")[1][:14], "xff": xff,
                                      "s": type(e).__name__})
            out["tab_hosts"] = hosts
            t0 = time.time()
            try:
                subs = search_subjects("Our Sticky Love", 2)
                out["search_subjects"] = len(subs or [])
            except Exception as e:
                out["search_subjects"] = "EXC " + str(e)[:80]
            out["search_s"] = round(time.time() - t0, 2)
            return self._send(200, json.dumps(out))

        m = re.match(r"^/debug/stream/(movie|series)/(tt\d+)(?::(\d+):(\d+))?$", path)
        if m:
            k = (q.get("k") or [""])[0] if q else ""
            if k != "mbx-dbg-7f3a":
                return self._send(404, json.dumps({"error": "not found"}))
            t0 = time.time()
            out = {"version": VERSION, "auth": bool(_AUTH_TOKEN),
                   "pool": len(_pool_all()), "circuit_open": not _plat_ok(),
                   "last_platform_error": dict(_PLAT_LAST),
                   "last_web_error": dict(_H5_LAST),
                   "phases_ms": dict(_PHASE)}
            try:
                # &b=<seconds> shrinks the player budget and &force=1 skips the
                # cache, so a partial list (and its background completion) can
                # be tested on purpose.
                b = float((q.get("b") or ["12"])[0] or 12)
                force = (q.get("force") or [""])[0] == "1"
                res = build_streams(m.group(1), m.group(2),
                                    int(m.group(3) or 1), int(m.group(4) or 1),
                                    _force=force, _budget=b)
                cards = res.get("streams") or []
                out["count"] = len(cards)
                out["names"] = [c.get("name") for c in cards]
            except Exception as e:
                out["error"] = str(e)[:120]
            out["ms"] = int((time.time() - t0) * 1000)
            return self._send(200, json.dumps(out))

        m = re.match(
            r"^/stream/(movie|series)/(tmdb:\d+|tt\d+|[a-z0-9]+)"
            r"(?::(\d+):(\d+))?\.json$", path)
        if m:
            ctype, oid = m.group(1), m.group(2)
            if ctype not in ("movie", "series"):
                return self._send(400, json.dumps({"error": "bad type"}))
            se = int(m.group(3) or 1)
            ep = int(m.group(4) or 1)
            if not (oid.startswith("tt") or oid.startswith("tmdb:")):
                return self._send(200, json.dumps({"streams": []}))
            res = build_streams(ctype, oid, se, ep)
            for s in res.get("streams", []):
                for key in [k for k in s if str(k).startswith("_")]:
                    s.pop(key, None)      # internal sort keys never reach Stremio
                if (s.get("url", "").startswith("/hls/")
                        or s.get("url", "").startswith("/dash/")
                        or s.get("url", "").startswith("/proxy/")
                        or s.get("url", "").startswith("/play/")):
                    s["url"] = self._host_base() + s["url"]
                for sub in s.get("subtitles") or []:
                    if sub.get("url", "").startswith("/sub/"):
                        sub["url"] = self._host_base() + sub["url"]
            return self._send(200, json.dumps(res))

        m = re.match(r"^/dash/(\d{5,25})/(\d{1,3})/(\d{1,5})/manifest\.mpd$", path)
        if m:
            body = dash_manifest(m.group(1), int(m.group(2)), int(m.group(3)))
            if body is None:
                return self._send(404, "no stream for this entry", "application/dash+xml")
            return self._send(200, body, "application/dash+xml; charset=utf-8")

        m = re.match(r"^/subvtt/([A-Za-z0-9_\-=]+)/([a-z0-9_]+)\.vtt$", path)
        if m:
            token = m.group(1) + "=" * ((4 - len(m.group(1)) % 4) % 4)
            try:
                src = base64.urlsafe_b64decode(token).decode()
            except Exception:
                return self._send(404, "WEBVTT\n\n# bad subtitle link\n",
                                  "text/vtt; charset=utf-8")
            body = _vtt_from_url(src)
            if body is None:
                return self._send(404, "WEBVTT\n\n# no subtitle for this entry\n",
                                  "text/vtt; charset=utf-8")
            return self._send(200, body, "text/vtt; charset=utf-8")

        m = re.match(r"^/sub/(\d{5,25})/(\d{1,3})/(\d{1,5})/([a-z0-9_]+)\.vtt$", path)
        if m:
            sid, use_se, use_ep, lan = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
            body = _lazy_sub(sid, use_se, use_ep, lan)
            if body is None:
                return self._send(404, "WEBVTT\n\n# no subtitle for this entry\n",
                                  "text/vtt; charset=utf-8")
            return self._send(200, body, "text/vtt; charset=utf-8")

        m = re.match(r"^/hls/(\d{5,25})/(\d{1,3})/(\d{1,5})/sub-([a-z0-9_]+)\.m3u8$", path)
        if m:
            body = hls_sub_playlist(m.group(1), int(m.group(2)), int(m.group(3)),
                                    m.group(4))
            if body is None:
                return self._send(404, "#EXTM3U\n#error no subtitle for this entry\n",
                                  "application/vnd.apple.mpegurl")
            return self._send(200, body, "application/vnd.apple.mpegurl")

        m = re.match(r"^/hls/(\d{5,25})/(\d{1,3})/(\d{1,5})/(master|v\d+|a\d+)\.m3u8$", path)
        if m:
            sid, use_se, use_ep, file = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
            body = _lazy_hls(sid, use_se, use_ep, file)
            if body is None:
                return self._send(404, "#EXTM3U\n#error no stream for this entry\n",
                                  "application/vnd.apple.mpegurl")
            return self._send(200, body, "application/vnd.apple.mpegurl")

        return self._send(404, json.dumps({"error": "not found"}))

# --------------------------------------------------------------------------
# keep-alive (anti-sleep) — auto-detected from Host header if env not set
# --------------------------------------------------------------------------

_KEEPALIVE_URL = None
_KEEPALIVE_LOCK = threading.Lock()

def _note_public_base(base):
    """Remember the first public-looking Host so we can self-ping."""
    global _KEEPALIVE_URL
    if PUBLIC_URL or not base:
        return
    host = base.split("//", 1)[-1].split(":")[0].lower()
    if (not host or host in ("localhost", "0.0.0.0") or host.startswith("127.")
            or host.startswith("10.") or host.startswith("192.168.")
            or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host)):
        return
    with _KEEPALIVE_LOCK:
        if _KEEPALIVE_URL:
            return
        _KEEPALIVE_URL = base
        threading.Thread(target=_keepalive_loop, daemon=True).start()
        print("keepalive auto-armed: %s" % base, flush=True)

def _keepalive_loop():
    # v1.7.1: NEVER exit. The public URL is learned from the first real
    # request's Host header (_note_public_base -> _KEEPALIVE_URL), so the
    # free-tier dyno can't silently lose its keepalive just because
    # PUBLIC_URL was never configured — no more 50s cold boots after idle.
    # Also warm the platform API (token + proxy pool) so the first stream
    # request already has a live session and returns cards immediately.
    while True:
        url = PUBLIC_URL or _KEEPALIVE_URL
        if url:
            try:
                requests.get(url + "/health", timeout=20)
            except Exception:
                pass
        # keep the platform API session warm (bootstrap token if missing)
        try:
            if not _AUTH_TOKEN:
                _bootstrap_token()
        except Exception:
            pass
        time.sleep(240)

def _api_warmup_loop():
    """Bootstrap the platform auth token on startup (background) and keep
    it alive, so the first stream request is fast and returns cards."""
    # give the proxy pool a moment to load from disk first
    time.sleep(3)
    try:
        _bootstrap_token()
    except Exception:
        pass
    while True:
        try:
            if not _AUTH_TOKEN:
                _bootstrap_token()
        except Exception:
            pass
        time.sleep(120)

def main():
    # The proxy pool must be ENABLED here: on a cloud host the platform API
    # answers 403/406 to the datacenter IP, and without the pool the addon has
    # no working egress, so every title shows zero cards. Localhost works
    # because a home IP is not flagged.
    _FREE_POOL_ON[0] = True
    _pool_load()
    threading.Thread(target=_keepalive_loop, daemon=True).start()
    threading.Thread(target=_api_warmup_loop, daemon=True).start()
    threading.Thread(target=_free_pool_loop, daemon=True).start()
    threading.Thread(target=_pool_train_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("MovieBox %s listening on :%d (keepalive=%s, stream_proxy=%s)"
          % (VERSION, PORT, bool(PUBLIC_URL), "on" if STREAM_PROXY_ON else "off"),
          flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
