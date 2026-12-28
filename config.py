import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_version(path: Path | None = None) -> str:
    source = path or (BASE_DIR / "pyproject.toml")
    try:
        with open(source, "rb") as f:
            pyproject = tomllib.load(f)
        return str(pyproject.get("project", {}).get("version", "1.0.0"))
    except Exception:
        return "1.0.0"


_version = _load_version()

@dataclass
class Settings:
    PORT: int = int(os.getenv("PORT", "8000"))
    HOST: str = os.getenv("HOST", "0.0.0.0")
    REQUEST_TIMEOUT: int = int(os.getenv("REQUEST_TIMEOUT", "15"))
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    # Optional public URL to ping, so free hosts do not put the addon to sleep.
    KEEP_ALIVE_URL: str = os.getenv("KEEP_ALIVE_URL", "https://aef24bf329f9-moviebox.baby-beamup.club") or os.getenv("RENDER_EXTERNAL_URL", "")
    KEEP_ALIVE_INTERVAL: int = int(os.getenv("KEEP_ALIVE_INTERVAL", "300"))
    # Signed CDN links were playable at 2.03 hours in tests. Use a safe 2 hour lifetime
    # and refresh before it ends. Override with SIGNED_URL_TTL if a longer value is measured.
    SIGNED_URL_TTL: int = int(os.getenv("SIGNED_URL_TTL", "7200"))
    SIGNED_URL_REFRESH_BUFFER: int = int(os.getenv("SIGNED_URL_REFRESH_BUFFER", "600"))
    # Stream files through this addon with the CDN Referer/UA and Range support.
    STREAM_PROXY: bool = os.getenv("STREAM_PROXY", "1").strip().lower() not in ("0", "false", "no", "off")
    STREAM_PROXY_HOSTS: str = os.getenv("STREAM_PROXY_HOSTS", "hakunaymatata.com,aoneroom.com")
    # HMAC secret for signed proxy links. If empty, a random secret is made at startup.
    STREAM_PROXY_SECRET: str = os.getenv("STREAM_PROXY_SECRET", "M4Tw3Hwo0_4kptpN35UUQjPKms_qQMCOX4kM9uUjCSs")
    # Lifetime of a signed proxy link in seconds.
    STREAM_PROXY_TTL: int = int(os.getenv("STREAM_PROXY_TTL", "3600"))
    # Public addon URL used for proxied stream links. Falls back to KEEP_ALIVE_URL or the request host.
    PUBLIC_BASE_URL: str = os.getenv("PUBLIC_BASE_URL", "https://aef24bf329f9-moviebox.baby-beamup.club")
    VERSION: str = _version

settings = Settings()
# trigger
