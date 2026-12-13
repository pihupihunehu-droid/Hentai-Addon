"""HLS / VTT proxy used by stream and subtitle responses.

The upstream media CDN serves fMP4 segments with ``.jpg`` names and an
``image/jpeg`` content type, so the proxy normalises the MIME type to
``video/mp4`` and rewrites every playlist URI through short-lived opaque
tokens. No media bytes are cached.
"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlparse

import aiohttp
from aiohttp import web

from . import config

log = logging.getLogger(__name__)

URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
MEDIA_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


@dataclass(slots=True)
class ProxyEntry:
    url: str
    created: float


_entries: dict[str, ProxyEntry] = {}


def _prune(now: float) -> None:
    expired = [key for key, entry in _entries.items() if now - entry.created > config.PROXY_TTL]
    for key in expired:
        _entries.pop(key, None)
    overflow = len(_entries) - config.PROXY_MAX_ENTRIES
    if overflow > 0:
        for key, _ in sorted(_entries.items(), key=lambda item: item[1].created)[:overflow]:
            _entries.pop(key, None)


def add_token(upstream_url: str) -> str:
    now = time.time()
    if len(_entries) >= config.PROXY_MAX_ENTRIES:
        _prune(now)
    token = secrets.token_hex(16)
    _entries[token] = ProxyEntry(url=upstream_url, created=now)
    return token


def get_token(token: str) -> str | None:
    entry = _entries.get(token)
    if entry is None:
        return None
    if time.time() - entry.created > config.PROXY_TTL:
        _entries.pop(token, None)
        return None
    return entry.url


def request_origin(request: web.Request) -> str:
    if config.PUBLIC_ORIGIN:
        return config.PUBLIC_ORIGIN
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme).split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host).split(",")[0].strip()
    return f"{proto}://{host}"


def _proxy_name(upstream_url: str) -> str:
    path = urlparse(upstream_url).path
    lower = path.lower()
    if lower.endswith(".m3u8"):
        return "index.m3u8"
    if lower.endswith(".vtt"):
        return "index.vtt"
    name = posixpath.basename(path) or "segment.bin"
    return quote(name, safe="._-")


def token_url(upstream_url: str, request: web.Request, base: str) -> str:
    token = add_token(upstream_url)
    return f"{request_origin(request)}{base}/proxy/{token}/{_proxy_name(upstream_url)}"


def rewrite_playlist(text: str, playlist_url: str, request: web.Request, base: str) -> str:
    def replace_uri(match: re.Match[str]) -> str:
        absolute = urljoin(playlist_url, match.group(1))
        if not absolute.startswith(("http://", "https://")):
            return match.group(0)
        return f'URI="{token_url(absolute, request, base)}"'

    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            lines.append(line)
            continue
        if stripped.startswith("#"):
            lines.append(URI_ATTR_RE.sub(replace_uri, line))
            continue
        absolute = urljoin(playlist_url, stripped)
        if absolute.startswith(("http://", "https://")):
            lines.append(token_url(absolute, request, base))
        else:
            lines.append(line)
    return "\n".join(lines) + "\n"


def parse_subtitle_tracks(playlist: str, playlist_url: str) -> list[tuple[str, str, str]]:
    """Return ``(url, language, label)`` for every SUBTITLES rendition."""
    tracks: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for line in playlist.splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith("#EXT-X-MEDIA:"):
            continue
        attrs: dict[str, str] = {}
        for match in MEDIA_ATTR_RE.finditer(stripped.split(":", 1)[1]):
            value = match.group(2)
            if value.startswith('"') and value.endswith('"'):
                value = value[1:-1]
            attrs[match.group(1).upper()] = value
        if attrs.get("TYPE", "").upper() != "SUBTITLES":
            continue
        uri = attrs.get("URI", "").strip()
        if not uri:
            continue
        absolute = urljoin(playlist_url, uri)
        if not absolute.startswith(("http://", "https://")) or absolute in seen:
            continue
        seen.add(absolute)
        tracks.append((absolute, attrs.get("LANGUAGE", "").strip(), attrs.get("NAME", "").strip()))
    return tracks


def normalize_lang(language: str, label: str) -> str:
    code = (language or "").strip().lower()
    aliases = {
        "en": "eng",
        "eng": "eng",
        "english": "eng",
        "hi": "hin",
        "hin": "hin",
        "hindi": "hin",
        "ja": "jpn",
        "jp": "jpn",
        "jpn": "jpn",
        "japanese": "jpn",
    }
    if code in aliases:
        return aliases[code]
    if code and len(code) <= 8 and code.replace("-", "").replace("_", "").isalpha():
        return code
    # Some upstream renditions carry a title-derived LANGUAGE value such as
    # "maid kyouiku ... 1-eng"; the real code is the trailing token.
    tail = re.split(r"[^a-z]+", code)[-1] if code else ""
    if tail in aliases:
        return aliases[tail]
    if tail and len(tail) in (2, 3):
        return tail
    lowered = (label or "").strip().lower()
    if "english" in lowered:
        return "eng"
    if "hindi" in lowered:
        return "hin"
    if "japanese" in lowered:
        return "jpn"
    return "und"


def title_for_lang(lang: str, fallback: str) -> str:
    names = {"eng": "English", "hin": "Hindi", "jpn": "Japanese", "und": "Subtitles"}
    label = (fallback or "").strip()
    # Title-derived labels (see normalize_lang) are not display names.
    if label and len(label) <= 40:
        return label
    return names.get(lang, lang)


def _upstream_headers(range_header: str | None = None) -> dict[str, str]:
    headers = {
        "User-Agent": config.MEDIA_UA,
        "Referer": config.MEDIA_REFERER,
        "Accept": "*/*",
    }
    if range_header:
        headers["Range"] = range_header
    return headers


async def _fetch_text_once(session: aiohttp.ClientSession, url: str) -> str:
    try:
        async with session.get(
            url,
            headers=_upstream_headers(),
            timeout=aiohttp.ClientTimeout(total=min(config.MEDIA_TIMEOUT, 10.0)),
            allow_redirects=True,
        ) as response:
            if response.status >= 400:
                log.warning("playlist fetch %s -> %s", url, response.status)
                return ""
            return await response.text(errors="replace")
    except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
        log.warning("playlist fetch failed: %s", exc)
        return ""


async def fetch_text(
    session: aiohttp.ClientSession,
    url: str,
    *,
    deadline: float = 1.8,
    stagger: float = 0.8,
) -> str:
    """Fetch a playlist/VTT for parsing, with one hedged retry.

    The CDN is normally fast but occasionally stalls for 2-3s. A second
    identical request after ``stagger`` seconds makes the slow tail much less
    likely without caching anything.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + deadline
    tasks = [asyncio.create_task(_fetch_text_once(session, url))]
    try:
        done, _ = await asyncio.wait(
            set(tasks),
            timeout=min(stagger, deadline),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            tasks.remove(task)
            result = task.result()
            if result:
                return result
            return ""  # a completed empty/404 response is not worth retrying

        if loop.time() < end:
            tasks.append(asyncio.create_task(_fetch_text_once(session, url)))

        while tasks:
            remaining = end - loop.time()
            if remaining <= 0:
                break
            done, _ = await asyncio.wait(
                set(tasks),
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                break
            for task in done:
                tasks.remove(task)
                result = task.result()
                if result:
                    return result
        return ""
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def proxy_response(request: web.Request, base: str, token: str) -> web.StreamResponse:
    target = get_token(token)
    if not target:
        return web.Response(status=404, text="proxy token expired or unknown")

    session: aiohttp.ClientSession = request.app["session"]
    upstream: aiohttp.ClientResponse | None = None
    lower_path = urlparse(target).path.lower()
    # Playlists and subtitles are small text files: fail fast so a stalled CDN
    # does not hold a player for the full media timeout. Segments keep the
    # longer media timeout because they carry the actual video bytes.
    timeout = config.MEDIA_TIMEOUT
    if lower_path.endswith((".m3u8", ".vtt")):
        timeout = min(config.MEDIA_TIMEOUT, 10.0)
    try:
        upstream = await session.get(
            target,
            headers=_upstream_headers(request.headers.get("Range")),
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=True,
        )

        if lower_path.endswith(".m3u8"):
            body = await upstream.text(errors="replace")
            if upstream.status >= 400:
                return web.Response(status=upstream.status, text=body)
            rewritten = rewrite_playlist(body, target, request, base)
            return web.Response(
                text=rewritten,
                status=200,
                content_type="application/vnd.apple.mpegurl",
                headers={"Cache-Control": "no-store"},
            )

        if lower_path.endswith(".vtt"):
            body = await upstream.read()
            return web.Response(
                body=body,
                status=upstream.status,
                content_type="text/vtt",
                charset="utf-8",
                headers={"Cache-Control": "no-store"},
            )

        response = web.StreamResponse(status=upstream.status)
        for header in ("Content-Length", "Content-Range", "Accept-Ranges"):
            value = upstream.headers.get(header)
            if value:
                response.headers[header] = value
        # fMP4 segments are served upstream as image/jpeg; players need video.
        response.headers["Content-Type"] = "video/mp4"
        response.headers["Cache-Control"] = "public, max-age=3600"
        await response.prepare(request)
        async for chunk in upstream.content.iter_chunked(64 * 1024):
            await response.write(chunk)
        await response.write_eof()
        return response
    except asyncio.TimeoutError:
        return web.Response(status=504, text="upstream media timed out")
    except (aiohttp.ClientError, ConnectionResetError) as exc:
        log.info("media proxy aborted: %s", exc)
        return web.Response(status=502, text="upstream media failed")
    finally:
        if upstream is not None:
            upstream.release()
