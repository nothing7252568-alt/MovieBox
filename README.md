# Stremio MovieBox

A lightweight and fast self hosted MovieBox addon for Stremio.

## Overview

This Stremio addon proxies and scrapes streams from MovieBox or ShowBox backend APIs and delivers them to your Stremio client. It is designed for simplicity, low overhead, and speed, making it suitable for self hosting in low resource environments.

## Features

* **Movies & Series:** Supports Stremio Cinemeta metadata.
* **Lightweight:** Minimal architecture with no unnecessary abstractions.
* **Fast Resolution:** Asynchronous scraping from backend providers.

## Project Structure

```text
server/
    app.py         # FastAPI application entrypoint
    routes.py      # Stremio API endpoints
    manifest.py    # Stremio Manifest configuration
moviebox/
    client.py      # HTTP Client handling proxying, signing, and tokens
    crypto.py      # Utilities for request signing and hashing
    parser.py      # Logic for parsing backend responses
    models.py      # Minimal data models for validation
streaming/
    provider.py    # Matches Cinemeta data to MovieBox entries
    metadata.py    # Fetches metadata from Cinemeta
config.py          # Centralized configuration
logger.py          # Standard structured logging
```

## Run with Python

Requires Python 3.12 or newer.

```bash
pip install -r requirements.txt
python main.py
```

The addon will be available at `http://localhost:8000`. To install it, paste `http://localhost:8000/manifest.json` into your Stremio search bar.

## Environment Variables

You can customize the addon with these environment variables.

<table>
  <tr>
    <th>Variable</th>
    <th>Description</th>
    <th>Default</th>
  </tr>
  <tr>
    <td><code>PORT</code></td>
    <td>Port to run the FastAPI app</td>
    <td><code>8000</code></td>
  </tr>
  <tr>
    <td><code>HOST</code></td>
    <td>Host interface to bind to</td>
    <td><code>0.0.0.0</code></td>
  </tr>
  <tr>
    <td><code>REQUEST_TIMEOUT</code></td>
    <td>Timeout for backend requests</td>
    <td><code>15</code></td>
  </tr>
  <tr>
    <td><code>LOG_LEVEL</code></td>
    <td>Application logging level</td>
    <td><code>INFO</code></td>
  </tr>
  <tr>
    <td><code>MOVIEBOX_SECRET_KEY_DEFAULT</code></td>
    <td>Default signing key</td>
    <td>provided internally</td>
  </tr>
  <tr>
    <td><code>HTTPS_PROXY</code>, <code>HTTP_PROXY</code></td>
    <td>Outbound proxy for MovieBox API. Use an India proxy if the host region gets a 403 region error.</td>
    <td>not set</td>
  </tr>
  <tr>
    <td><code>NO_PROXY</code></td>
    <td>Hosts that should not use the proxy. Keep Cinemeta, MovieBox website, and localhost direct.</td>
    <td>not set</td>
  </tr>
  <tr>
    <td><code>KEEP_ALIVE_URL</code></td>
    <td>Public addon URL for self-ping. Render sets <code>RENDER_EXTERNAL_URL</code> automatically.</td>
    <td>empty</td>
  </tr>
  <tr>
    <td><code>KEEP_ALIVE_INTERVAL</code></td>
    <td>Seconds between token refresh and self-ping. Minimum is 5.</td>
    <td><code>300</code></td>
  </tr>
  <tr>
    <td><code>SIGNED_URL_TTL</code></td>
    <td>Assumed signed CDN link lifetime in seconds. Links tested playable past 2 hours.</td>
    <td><code>7200</code></td>
  </tr>
  <tr>
    <td><code>SIGNED_URL_REFRESH_BUFFER</code></td>
    <td>Seconds before TTL when links are refreshed.</td>
    <td><code>600</code></td>
  </tr>
  <tr>
    <td><code>STREAM_PROXY</code></td>
    <td>Play streams through the addon. It adds the CDN Referer/User-Agent headers and supports Range requests. Set to <code>0</code> to return direct CDN links.</td>
    <td><code>1</code></td>
  </tr>
  <tr>
    <td><code>STREAM_PROXY_HOSTS</code></td>
    <td>Comma-separated CDN domains allowed through the stream proxy. Subdomains are included.</td>
    <td><code>hakunaymatata.com,aoneroom.com</code></td>
  </tr>
  <tr>
    <td><code>STREAM_PROXY_SECRET</code></td>
    <td>Secret used to sign stream proxy links. Set a long random value in production. If empty, a random secret is generated at startup, so links stop working after a restart.</td>
    <td>empty</td>
  </tr>
  <tr>
    <td><code>STREAM_PROXY_TTL</code></td>
    <td>Lifetime of a signed stream proxy link in seconds. An expired link returns HTTP 400. Reload the stream list to get a new link.</td>
    <td><code>3600</code></td>
  </tr>
  <tr>
    <td><code>PUBLIC_BASE_URL</code></td>
    <td>Public URL of the addon, used to build proxied stream links. Falls back to <code>KEEP_ALIVE_URL</code> and then the request host.</td>
    <td>empty</td>
  </tr>
</table>

## Deploy

Use this start command on the host:

```bash
python main.py
```

The app binds to `0.0.0.0` and uses the host `PORT` variable. Asset paths are based on the project folder, so the app works even when started from another working directory.

1. Set `HTTPS_PROXY` and `HTTP_PROXY` only if the host gets a MovieBox region error. Add `NO_PROXY=v3-cinemeta.strem.io,cinemeta-live.strem.io,h5-api.aoneroom.com,moviebox01.com,localhost,127.0.0.1` with it.
2. On a free host, set `KEEP_ALIVE_URL=https://your-addon.example.com` so the addon pings its own `/health` endpoint.
3. After deploy, open `https://your-addon.example.com/health` and `https://your-addon.example.com/manifest.json`.
4. Set `PUBLIC_BASE_URL=https://your-addon.example.com` so proxied stream links use the public HTTPS URL. `KEEP_ALIVE_URL` also works as a fallback.
5. Set `STREAM_PROXY_SECRET` to a long random value (for example 32+ characters). This signs proxy links, so nobody can use the addon as an open proxy. Use the same value on all workers.
6. Install the public manifest URL in Stremio. Do not use a localhost URL.

## Development

The project uses `uv` for dependency management.

1. Install `uv`: `pip install uv`
2. Sync dependencies: `uv sync`
3. Run the server: `uv run python main.py`
4. Or run in dev mode: `uv run fastapi dev server/app.py`
