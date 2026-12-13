"""Runtime configuration for the H-Hentai addon.

Everything is driven by environment variables so the same tree can run on a
laptop, a VPS, or inside Docker without edits.
"""

from __future__ import annotations

import os
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


HOST = os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT = _int("PORT", 8080)

# Prefer IPv4. The warden JWT is bound to the egress IP, and on this host the
# AAAA lookup alone can take ~5s; binding the token to the IPv4 address keeps
# both the token and every API call fast. Set FORCE_IPV4=0 on IPv6-only hosts.
FORCE_IPV4 = os.getenv("FORCE_IPV4", "1").strip().lower() not in {"0", "false", "no", "off"}


API_TIMEOUT = _float("API_TIMEOUT", 15.0)
# Hard per-request budget for upstream JSON calls (first attempt + token
# refresh + retry). The upstream stalls/timeouts frequently — especially
# first-time title generation (2.7-7s+) — so this is deliberately generous:
# a slow-but-successful response beats a fast 502. Warm titles still answer
# in well under a second.
API_DEADLINE = _float("API_DEADLINE", 15.0)
MEDIA_TIMEOUT = _float("MEDIA_TIMEOUT", 30.0)
PROXY_TTL = _int("PROXY_TTL", 12 * 60 * 60)
PROXY_MAX_ENTRIES = _int("PROXY_MAX_ENTRIES", 8192)

TOKEN = os.getenv("HHAVEN_TOKEN", "").strip() or None
TOKEN_FILE = Path(
    os.getenv("HHAVEN_TOKEN_FILE", "").strip()
    or PROJECT_DIR / ".hh_token"
)

# Scheme + host used for links returned in JSON / the install page. Empty means
# "derive from the incoming request", which is correct behind most proxies.
PUBLIC_ORIGIN = os.getenv("PUBLIC_ORIGIN", "").strip().rstrip("/") or None

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"

# Upstream media server expects a player-ish identity; both direct and proxied
# stream entries use these.
MEDIA_UA = "ExoPlayerLib/2.19.1"
MEDIA_REFERER = "https://hentaihaven.xxx/"
