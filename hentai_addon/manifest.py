"""Manifest and install-page payloads."""

from __future__ import annotations

import html
from typing import Any
from urllib.parse import quote

ADDON_ID = "in.hhentai.haven"
ADDON_NAME = "H-Hentai"
ADDON_VERSION = "1.0.0"
ID_PREFIX = "hh-"

# catalog id -> display name. "all" paginates; the rest are slices of the
# upstream home payload.
CATALOGS: tuple[tuple[str, str], ...] = (
    ("latest", "Latest"),
    ("trending", "Trending"),
    ("uncensored", "Uncensored"),
    ("tentacle", "Tentacle"),
    ("incest", "Incest"),
    ("yuri", "Yuri"),
    ("ecchi", "Ecchi"),
    ("all", "All"),
)

HOME_SOURCES = {
    "latest": "last",
    "trending": "trending_month",
    "uncensored": "uncensored",
    "tentacle": "tentacle",
    "incest": "incest",
    "yuri": "yuri",
    "ecchi": "ecchi",
}

CATALOG_ALIASES = {
    "recent": "latest",
    "popular": "trending",
    "hentai": "all",
    "everything": "all",
}


def catalog_extra() -> list[dict[str, Any]]:
    return [
        {"name": "search", "isRequired": False},
        {"name": "skip", "isRequired": False},
    ]


def manifest_body() -> dict[str, Any]:
    return {
        "id": ADDON_ID,
        "version": ADDON_VERSION,
        "name": ADDON_NAME,
        "description": (
            "Hentai Haven catalogue — latest, trending and genre collections, "
            "full episode lists, HLS streams and subtitles."
        ),
        "types": ["series"],
        "idPrefixes": [ID_PREFIX],
        "resources": ["catalog", "meta", "stream", "subtitles"],
        "catalogs": [
            {
                "type": "series",
                "id": catalog_id,
                "name": f"{ADDON_NAME} · {label}",
                "extra": catalog_extra(),
            }
            for catalog_id, label in CATALOGS
        ],
    }


def install_page(origin: str) -> str:
    manifest_url = f"{origin}/hentai.json"
    encoded = quote(manifest_url, safe="")
    deep_link = f"hiotaku://addon/install?url={encoded}"
    safe_manifest = html.escape(manifest_url, quote=True)
    safe_link = html.escape(deep_link, quote=True)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>{ADDON_NAME} addon for Hiotaku</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{{color-scheme:dark}}
body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#0b0b12;color:#f2f2f5;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}}
.card{{background:#151522;border:1px solid #26263a;border-radius:16px;padding:28px;max-width:460px;width:92%;text-align:center;box-shadow:0 18px 60px rgba(0,0,0,.35)}}
h1{{margin:0 0 8px;font-size:24px;letter-spacing:.2px}}
.tag{{display:inline-block;font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#ff8ab5;background:#2a1420;border:1px solid #4a2034;border-radius:999px;padding:4px 10px;margin-bottom:14px}}
p{{color:#9a9ab0;font-size:14px;line-height:1.55;margin:10px 0}}
a.btn{{display:block;background:#d6336c;color:#fff;text-decoration:none;font-weight:650;padding:13px;border-radius:10px;margin:18px 0 10px}}
button{{background:#1d1d2e;color:#d6d6e8;border:1px solid #34344a;padding:10px 14px;border-radius:10px;cursor:pointer;width:100%}}
button:hover{{border-color:#4a4a68}}
code{{display:block;background:#0e0e18;border-radius:8px;padding:10px;font-size:12px;word-break:break-all;margin-top:14px;color:#8f8fb0}}
.warn{{font-size:12px;color:#7d7d95;margin-top:18px}}
</style></head><body><div class="card">
<span class="tag">18+ · standalone addon</span>
<h1>{ADDON_NAME}</h1>
<p>Hentai Haven catalogue with latest, trending and genre collections. Every title is a series with full episode metadata, HLS streams and subtitles.</p>
<a class="btn" href="{safe_link}">Install in Hiotaku</a>
<button id="copy" type="button">Copy manifest link</button>
<code id="manifest">{safe_manifest}</code>
<p class="warn">Manifest: <b>/hentai.json</b> · Resources live under <b>/hentai/</b>. Adult content — 18+ only.</p>
<script>
document.getElementById('copy').addEventListener('click', async function () {{
  var url = document.getElementById('manifest').textContent.trim();
  try {{ await navigator.clipboard.writeText(url); this.textContent = 'Copied!'; }}
  catch (e) {{ this.textContent = url; }}
}});
</script>
</div></body></html>"""
