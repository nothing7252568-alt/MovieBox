# MovieBox — Stremio Addon

Stremio addon for **movieboxonline.net**. It gives stream cards for the titles
you already open in Stremio and plays them from the site's own CDN.

## Features

- 🎯 **Streams only** — no catalogs, so nothing is added to Stremio's Discover
- 🖼 **IMDb metadata** — Cinemeta / IMDb / TMDB title matching
- ⚡ **Direct CDN playback** — every card is the CDN's own MP4 URL, with the
  `Referer` the CDN asks for. Video bytes never pass through this server
- 🎞 **Every season, every dub** — one card per audio language, in H.264, so
  a HEVC-only copy is never the only card (Hindi, English and Original also
  get a 480p copy)
- 🗣 **MovieBox-style naming** — `Movie Name [Hindi]` with a
  `Language: Hindi | Quality: 1080p | Codec: H.264` description

## How playback works

The manifest exposes one resource only: `stream`. There are no catalogs and no
`/catalog/` route.

1. Stremio asks for `stream/{movie|series}/tt…[:season:episode]`.
2. The addon matches the title and asks the site's own web API
   (`h5-api.aoneroom.com/wefeed-h5api-bff`, the backend behind
   movieboxonline.net): `subject/search`, then `detail` (the dub list), then
   `subject/download` with the season and episode (falling back to
   `subject/play` if needed). This prioritizes the responsive endpoint for
   first-open playback while retaining the alternate source path.
3. Each file's **CDN URL** becomes the stream URL unchanged. The CDN only
   wants a `movieboxonline.net` Referer, so the card carries
   `behaviorHints.proxyHeaders.request` with that Referer (and the source's
   cookie / signed header when it sends one). The player reads the CDN
   directly — zero video bytes through this server.
4. Hindi, English and Original also get a 480p card when a 1080p file exists,
   so a slow line still plays.
5. Subtitles come from the same API: 14+ languages, converted to WebVTT on
   `/subvtt/…` (small text only).
6. If the web API does not answer, the addon falls back to the mobile app
   catalogue (`ugc/…`), and DASH-only sources still ride the text-only HLS
   bridge (`/hls/…`).

### Why not `play-info`

`subject-api/play-info` answers a guest with a decoy: one 23-second, 0.8 MB
clip for every title (the vendor's "update the app" notice). The addon uses
that endpoint only as a fallback, and drops every answer that comes from
`macdn.aoneroom.com`, has a placeholder `&t=1` stamp or lasts under two
minutes, so a title without a real source shows no card instead of the advert.

Signed CDN links live a few hours. Cards are cached for 30 minutes, play rows
for 10, and an expired link is never handed to the player.

## Environment variables

| Var | Default | Purpose |
| --- | --- | --- |
| `PORT` | `7000` | server port |
| `MOVIEBOX_PUBLIC_URL` | — | enables the anti-sleep keep-alive |
| `TMDB_API_KEY` | shared key | IMDb resolution fallback |
| `STREAM_PROXY` | `off` | `off` = direct URLs, `auto` = proxy only CDNs that reject players, `on` = proxy all (web-API cards are always direct) |
| `MOVIEBOX_PROXY` | — | optional egress proxy for platform API calls |
| `MOVIEBOX_PROXY_LIST` | — | comma-separated egress proxy pool |
| `MOVIEBOX_PROXY_SOURCE` | public list | URL of the auto-refreshed free proxy list |
| `SCRAPEDO_TOKEN` | — | optional egress fallback (rotating residential exits) |

## When the deploy shows no streams

The platform API answers `403` / `406` to datacenter IPs (Render, Railway,
Fly, VPS). A home IP is not flagged, so the addon works on localhost and can
show zero cards once deployed. The addon handles this alone by routing blocked
calls through its free proxy pool, but free proxies are slow and often dead.

Open `https://<your-service>/health` and read these fields:

| Field | Meaning |
| --- | --- |
| `auth_token` | `false` = no token, so no call can succeed |
| `free_pool` | working proxy exits the addon found (0 = none) |
| `last_platform_error` | last failing status, host and path |
| `platform_circuit` | `open` = the addon is silent for 5 minutes after 4 failures |

If `last_platform_error` shows `http403` / `http406`, the host IP is flagged.
Confirmed on Render: every API host answers `403 FORBIDDEN` to the datacenter
IP, with and without `X-Forwarded-For`. Check it yourself with
`https://<your-service>/debug/ping?k=mbx-dbg-7f3a` — the `tab_hosts` list shows
the real status of each host.

One call now tries 3 pool exits, then Scrape.do, then direct, and stops after
14 seconds so the player still gets an answer. Two reliable fixes:

1. **Scrape.do (free tier, 1000 calls/month)** — create a token and set
   `SCRAPEDO_TOKEN`. Blocked calls then ride residential exits.
2. **Rotating residential proxy** — set `MOVIEBOX_PROXY` to
   `http://user:pass@gate.host:port`, or put several in `MOVIEBOX_PROXY_LIST`.

Then restart the service. `/health` must show `free_pool` above 0 or a
`scrape_do` token before streams appear.

### Stream proxy and playback

`STREAM_PROXY=auto` (default) keeps the server out of the way except where it
must step in. Measured on the CDNs:

| Host | Request | Answer |
| --- | --- | --- |
| `bcdnxw.hakunaymatata.com` (web API) | browser User-Agent + site `Referer` | `206` — works |
| `bcdnxw.hakunaymatata.com` | no `Referer` | `429` |
| `bcdn.hakunaymatata.com` (app API) | app User-Agent | `206` — works |
| `bcdn.hakunaymatata.com` | any other User-Agent | `428 Forbidden` |

Web-API cards are always direct: the card carries the Referer the CDN wants,
so the player reads the CDN itself. Old app-API cards on the UA-locked host
still ride `/proxy/<token>`, which sends the app User-Agent.

- `Range` requests are forwarded; `206 Partial Content` and `Content-Range`
  are kept, so seeking works
- `HEAD` and `OPTIONS` are answered, so players that probe first also work
- `Access-Control-Allow-Origin: *` is sent, so browser players work
- bytes are streamed in 64 KB chunks, never buffered in memory
- only the source's own CDN hosts are allowed

Note: in `auto` mode the video bytes pass through this server. Render's free
plan allows 100 GB a month, about 58 films at 1.7 GB each. `STREAM_PROXY=off`
returns direct URLs and no server bandwidth, but then only a player that can
send the app User-Agent will play them.

## Self-hosting (Render)

1. Push this repo to GitHub and create a **Web Service** on Render
   (runtime: **Docker**).
2. Add the environment variable
   `MOVIEBOX_PUBLIC_URL = https://<your-service>.onrender.com`.
3. Install in Stremio: `https://<your-service>.onrender.com/manifest.json`

When the host uses a reverse proxy with an internal container port, set
`MOVIEBOX_PUBLIC_URL` to the public HTTPS hostname without the internal port.
Then install the addon from `https://<your-host>/manifest.json`. No public URL
is hardcoded in the code.

## Tests

```
python3 test_moviebox.py
```

---
*This addon reads movieboxonline.net for personal use. All content belongs to
the original platform.*
