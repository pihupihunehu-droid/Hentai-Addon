"""aiohttp application: Hiotaku addon routes for H-Hentai."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from aiohttp import web
from hhaven import exceptions

from . import config, hls, manifest, mapping
from .upstream import HavenClient

log = logging.getLogger(__name__)

MANIFEST_PATHS = {
    "/hentai.json",
    "/hhentai.json",
    "/manifest.json",
    "/hentai/manifest.json",
    "/hhentai/manifest.json",
}

BASE_PREFIXES = {"hentai", "hhentai"}
ALL_PAGE_SIZE = 21
PAGE_LIMIT = 20


def json_response(payload: dict[str, Any], status: int = 200) -> web.Response:
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})


def detail(status: int, message: str) -> web.Response:
    return json_response({"detail": message}, status=status)


@web.middleware
async def common_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    started = time.perf_counter()
    if request.method == "OPTIONS":
        response: web.StreamResponse = web.Response(status=204)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = detail(exc.status, exc.reason or "request failed")
        except Exception:
            log.exception("unhandled error for %s", request.raw_path)
            response = detail(500, "internal server error")

    response.headers.setdefault("Access-Control-Allow-Origin", "*")
    response.headers.setdefault("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
    response.headers.setdefault("Access-Control-Allow-Headers", "*")
    response.headers.setdefault("Access-Control-Expose-Headers", "Content-Length, Content-Range")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if "/proxy/" not in request.path:
        response.headers.setdefault("Cache-Control", "no-store")

    elapsed = time.perf_counter() - started
    response.headers["X-Response-Time"] = f"{elapsed * 1000:.0f}ms"
    log.log(
        logging.DEBUG if "/proxy/" in request.path else logging.INFO,
        "%s %s -> %s %.3fs",
        request.method,
        request.raw_path,
        response.status,
        elapsed,
    )
    return response


def parse_extras(raw: str) -> tuple[str, int]:
    search = ""
    skip = 0
    if raw:
        params = parse_qs(raw, keep_blank_values=True)
        if "search" not in params and "skip" not in params and "%" in raw:
            # Some clients percent-encode the whole extras segment.
            params = parse_qs(unquote(raw), keep_blank_values=True)
        search = (params.get("search") or [""])[0]
        raw_skip = (params.get("skip") or ["0"])[0]
        try:
            skip = max(0, int(raw_skip))
        except (TypeError, ValueError):
            skip = 0
    return search, skip


async def home_items(client: HavenClient, source: str) -> list[Any]:
    payload = await client.api("hentai/home")
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    items = data.get(source)
    return items if isinstance(items, list) else []


async def all_page(
    client: HavenClient, page: int, deadline: float = config.API_DEADLINE
) -> tuple[list[dict[str, Any]], int]:
    payload = await client.api(f"hentai/all?p={page}", deadline=deadline)
    data = payload.get("data")
    if not isinstance(data, dict):
        return [], 0
    items = data.get("hentais")
    if not isinstance(items, list):
        return [], 0
    try:
        total_pages = int(data.get("total_pages") or 0)
    except (TypeError, ValueError):
        total_pages = 0
    return mapping.catalog_previews(items), total_pages


async def all_items(client: HavenClient, skip: int) -> list[dict[str, Any]]:
    """Return a fixed 20-item window starting at ``skip``.

    Upstream pages hold 21 titles, so a plain page slice would make
    fixed-increment clients (skip 0, 20, 40, ...) skip the last title of every
    page. Fetching at most one extra page keeps the window contiguous.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + config.API_DEADLINE
    page = skip // ALL_PAGE_SIZE + 1
    offset = skip % ALL_PAGE_SIZE
    previews, total_pages = await all_page(client, page, deadline=max(0.05, end - loop.time()))
    window = previews[offset:]

    while len(window) < PAGE_LIMIT and (not total_pages or page < total_pages):
        remaining = end - loop.time()
        if remaining <= 0.05:
            break
        page += 1
        try:
            more, total_pages = await all_page(client, page, deadline=remaining)
        except exceptions.HHavenException:
            break  # keep the partial window instead of failing the catalog
        if not more:
            break
        window.extend(more)
    return window[:PAGE_LIMIT]


async def search_items(client: HavenClient, query: str) -> list[Any]:
    payload = await client.api(f"search?q={quote_plus(query)}")
    data = payload.get("data")
    if isinstance(data, list):
        return data
    return []


async def catalog_handler(
    request: web.Request,
    base: str,
    catalog_type: str,
    catalog_id: str,
    extras: str,
) -> web.Response:
    if catalog_type != "series":
        return json_response({"metas": []})

    catalog_id = manifest.CATALOG_ALIASES.get(catalog_id, catalog_id)
    search, skip = parse_extras(extras)
    client: HavenClient = request.app["client"]

    try:
        if search:
            raw = await search_items(client, search)
            previews = mapping.catalog_previews(raw)
            metas = previews[skip : skip + PAGE_LIMIT]
        elif catalog_id == "all":
            metas = await all_items(client, skip)
        elif catalog_id in manifest.HOME_SOURCES:
            raw = await home_items(client, manifest.HOME_SOURCES[catalog_id])
            previews = mapping.catalog_previews(raw)
            metas = previews[skip : skip + PAGE_LIMIT]
        else:
            metas = []
    except exceptions.HHavenException as exc:
        log.warning("catalog %s failed: %s", catalog_id, exc)
        metas = []
    except Exception:
        log.exception("catalog %s failed", catalog_id)
        metas = []

    # Titles a user is about to open: start upstream generation now, in the
    # background (payload discarded), so the meta tap afterwards is fast.
    for preview in metas:
        parsed = mapping.parse_id(str(preview.get("id") or ""))
        if parsed is not None:
            client.schedule_warm(parsed[0])

    return json_response({"metas": metas})


async def fetch_post(client: HavenClient, post_id: str) -> dict[str, Any] | None:
    payload = await client.api(f"hentai/{post_id}")
    data = payload.get("data")
    return data if isinstance(data, dict) else None


async def meta_handler(request: web.Request, base: str, meta_type: str, raw_id: str) -> web.Response:
    parsed = mapping.parse_id(raw_id)
    if parsed is None:
        return detail(404, "not found")
    post_id, _ = parsed
    client: HavenClient = request.app["client"]

    try:
        post = await fetch_post(client, post_id)
    except exceptions.HHavenException as exc:
        if exc.status == 404:
            return detail(404, "not found")
        log.warning("meta %s failed: %s", post_id, exc)
        client.schedule_warm(post_id)  # finish upstream generation for the retry
        return detail(502, "upstream unavailable")

    if post is None:
        return detail(404, "not found")
    meta = mapping.build_meta(post)
    if meta is None:
        return detail(404, "not found")
    return json_response({"meta": meta})


async def resolve_episode(
    client: HavenClient, raw_id: str
) -> tuple[str, str, str] | None:
    """Return ``(master_playlist, post_id, chapter_id)`` for an addon id."""
    parsed = mapping.parse_id(raw_id)
    if parsed is None:
        return None
    post_id, chapter_id = parsed

    if chapter_id is None:
        post = await fetch_post(client, post_id)
        if post is None:
            return None
        episode = mapping.first_episode(post)
        if episode is None:
            return None
        resolved = mapping.as_int(episode.get("chapter_id"))
        if resolved is None:
            return None
        content = mapping.episode_content(post, resolved)
        return (content, post_id, str(resolved)) if content else None

    payload = await client.api(f"hentai/{post_id}/episode/{chapter_id}")
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    content = mapping.content_of_episode(data)
    return (content, post_id, chapter_id) if content else None


async def stream_handler(request: web.Request, base: str, stream_type: str, raw_id: str) -> web.Response:
    if stream_type != "series":
        return json_response({"streams": []})

    client: HavenClient = request.app["client"]
    try:
        # resolve_episode may make two upstream calls; cap it as a whole so
        # the stream response also stays inside the latency budget.
        resolved = await asyncio.wait_for(
            resolve_episode(client, raw_id), timeout=config.API_DEADLINE
        )
    except asyncio.TimeoutError:
        log.warning("stream %s timed out", raw_id)
        return json_response({"streams": []})
    except exceptions.HHavenException as exc:
        log.warning("stream %s failed: %s", raw_id, exc)
        return json_response({"streams": []})
    except Exception:
        log.exception("stream %s failed", raw_id)
        return json_response({"streams": []})

    if resolved is None:
        return json_response({"streams": []})

    content, post_id, chapter_id = resolved
    proxied = hls.token_url(content, request, base)
    filename = f"hhentai-{post_id}-e{chapter_id}.m3u8"
    description = "HLS · Auto"

    streams = [
        {
            "name": "H-Hentai",
            "description": description,
            "url": proxied,
            "behaviorHints": {"filename": filename},
        },
    ]

    # Direct mode only when segments can be fetched by a player without our
    # proxy. Lengs-hosted streams use cross-domain segment CDNs that require
    # an Origin header the player will not forward, so direct breaks (403/523).
    host = (urlparse(content).hostname or "").lower()
    if "lengs" not in host:
        streams.append(
            {
                "name": "H-Hentai Direct",
                "description": "HLS · direct",
                "url": content,
                "headers": {
                    "User-Agent": "ExoPlayerLib/2.19.1",
                    "Referer": "https://hentaihaven.xxx/",
                    "Origin": "https://hentaihaven.xxx",
                },
                "behaviorHints": {"filename": filename},
            }
        )
    return json_response({"streams": streams})


async def subtitles_handler(
    request: web.Request, base: str, subtitle_type: str, raw_id: str
) -> web.Response:
    if subtitle_type != "series":
        return json_response({"subtitles": []})

    client: HavenClient = request.app["client"]

    async def collect() -> list[dict[str, Any]]:
        resolved = await resolve_episode(client, raw_id)
        if resolved is None:
            return []
        content, post_id, chapter_id = resolved
        playlist = await hls.fetch_text(
            request.app["session"], content, deadline=6.0
        )
        if not playlist:
            return []

        subtitles: list[dict[str, Any]] = []
        for index, (url, language, label) in enumerate(
            hls.parse_subtitle_tracks(playlist, content)
        ):
            lang = hls.normalize_lang(language, label)
            subtitles.append(
                {
                    "id": f"hh-sub-{post_id}-{chapter_id}-{lang}-{index}",
                    "lang": lang,
                    "label": hls.title_for_lang(lang, label),
                    "url": hls.token_url(url, request, base),
                }
            )
        return subtitles

    try:
        # Bound the whole lookup by the API deadline even when the upstream
        # stalls. An empty list is valid: Hiotaku simply shows no captions.
        subtitles = await asyncio.wait_for(collect(), timeout=config.API_DEADLINE - 0.1)
    except asyncio.TimeoutError:
        log.warning("subtitles %s timed out", raw_id)
        subtitles = []
    except exceptions.HHavenException as exc:
        log.warning("subtitles %s failed: %s", raw_id, exc)
        subtitles = []
    except Exception:
        log.exception("subtitles %s failed", raw_id)
        subtitles = []

    return json_response({"subtitles": subtitles})


async def dispatch(request: web.Request) -> web.StreamResponse:
    raw_path, _, raw_query = request.raw_path.partition("?")
    raw_segments = [segment for segment in raw_path.split("/") if segment]
    if not raw_segments:
        return install_page(request)

    cleaned = "/" + "/".join(raw_segments)
    if cleaned in MANIFEST_PATHS:
        return manifest_response()
    if cleaned == "/healthz":
        return json_response(
            {
                "ok": True,
                "token": request.app["client"].token_ready,
                "addon": manifest.ADDON_ID,
                "version": manifest.ADDON_VERSION,
            }
        )
    if cleaned in ("/favicon.ico", "/robots.txt"):
        return web.Response(status=204)

    segments = [unquote(segment) for segment in raw_segments]
    raw_rest = raw_segments
    if segments[0] in BASE_PREFIXES:
        base = "/" + segments[0]
        segments = segments[1:]
        raw_rest = raw_segments[1:]
        if not segments:
            return install_page(request)
    else:
        base = ""

    if segments in (["manifest.json"], ["manifest"]):
        return manifest_response()
    if segments == ["install"]:
        return install_page(request)
    if segments[0] == "proxy":
        if len(segments) < 2:
            raise web.HTTPNotFound()
        return await hls.proxy_response(request, base, unquote(raw_rest[1]))

    if segments[-1].endswith(".json"):
        segments[-1] = segments[-1][:-5]
        if raw_rest and raw_rest[-1].endswith(".json"):
            raw_rest = [*raw_rest[:-1], raw_rest[-1][:-5]]
    if not segments or not segments[0]:
        raise web.HTTPNotFound()

    route = segments[0]
    if route == "catalog" and len(segments) >= 3:
        # Keep the raw extras segment: parse_qs must see %26 inside a search
        # value as data, not as a separator. Real query strings are accepted too.
        if len(raw_rest) > 3:
            extras = "/".join(raw_rest[3:])
        else:
            extras = raw_query
        return await catalog_handler(request, base, segments[1], segments[2], extras)
    if route == "meta" and len(segments) == 3:
        return await meta_handler(request, base, segments[1], segments[2])
    if route == "stream" and len(segments) >= 3:
        return await stream_handler(request, base, segments[1], segments[2])
    if route == "subtitles" and len(segments) >= 3:
        return await subtitles_handler(request, base, segments[1], segments[2])
    raise web.HTTPNotFound()


def manifest_response() -> web.Response:
    return json_response(manifest.manifest_body())


def install_page(request: web.Request) -> web.Response:
    origin = hls.request_origin(request)
    return web.Response(
        text=manifest.install_page(origin),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


def create_app(client: HavenClient, session: Any) -> web.Application:
    app = web.Application(middlewares=[common_middleware])
    app["client"] = client
    app["session"] = session
    app.router.add_route("*", "/", dispatch)
    app.router.add_route("*", "/{tail:.*}", dispatch)
    return app
