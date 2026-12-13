#!/usr/bin/env python3
"""End-to-end smoke test for a running H-Hentai instance.

Usage: python scripts/smoke_test.py [http://127.0.0.1:8080]
"""

from __future__ import annotations

import asyncio
import sys
import time
from urllib.parse import quote

import aiohttp

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080").rstrip("/")
# Upstream stalls are common; the addon budget is 15s (API_DEADLINE).
LIMIT = 15.0
failures: list[str] = []


def check(condition: bool, message: str) -> None:
    if condition:
        print(f"  ok   {message}")
    else:
        print(f"  FAIL {message}")
        failures.append(message)


async def get(session: aiohttp.ClientSession, path: str) -> tuple[aiohttp.ClientResponse, bytes, float]:
    started = time.perf_counter()
    async with session.get(BASE + path) as response:
        body = await response.read()
        elapsed = time.perf_counter() - started
    return response, body, elapsed


async def timed_json(session: aiohttp.ClientSession, label: str, path: str) -> tuple[dict, float]:
    response, body, elapsed = await get(session, path)
    print(f"- {label}: {response.status} {elapsed:.3f}s ({len(body)} bytes)")
    check(response.status == 200, f"{label} status 200")
    check(elapsed < LIMIT, f"{label} under {LIMIT:.1f}s")
    try:
        return await response.json(content_type=None), elapsed
    except Exception:
        check(False, f"{label} returned JSON")
        return {}, elapsed


def extras(search: str, skip: int = 0) -> str:
    return quote(f"search={search}&skip={skip}", safe="=&")


async def main() -> int:
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        print(f"Base: {BASE}")
        health, _, _ = await get(session, "/healthz")
        check(health.status == 200, "healthz 200")

        manifest, _ = await timed_json(session, "manifest", "/hentai.json")
        check("catalog" in manifest.get("resources", []), "manifest declares catalog")
        check(manifest.get("idPrefixes") == ["hh-"], "manifest idPrefixes hh-")
        check(bool(manifest.get("catalogs")), "manifest has catalogs")

        latest, _ = await timed_json(session, "catalog latest", "/hentai/catalog/series/latest.json")
        latest_metas = latest.get("metas") or []
        check(bool(latest_metas), "latest catalog has items")

        all_page, _ = await timed_json(session, "catalog all", "/hentai/catalog/series/all.json")
        check(bool(all_page.get("metas")), "all catalog has items")

        search_a, _ = await timed_json(
            session,
            "search (search,skip)",
            f"/hentai/catalog/series/latest/{extras('Maid Kyouiku')}.json",
        )
        search_b, _ = await timed_json(
            session,
            "search (skip,search)",
            f"/hentai/catalog/series/latest/{quote('skip=0&search=Maid Kyouiku', safe='=&')}.json",
        )
        search_metas = search_a.get("metas") or []
        check([m.get("id") for m in search_metas] == [m.get("id") for m in search_b.get("metas") or []],
              "extras order does not change search results")

        title = (search_metas or latest_metas)[0]
        title_id = title["id"]
        meta_path = f"/hentai/meta/series/{title_id}.json"
        response, body, elapsed = await get(session, meta_path)
        print(f"- meta: {response.status} {elapsed:.3f}s ({len(body)} bytes)")
        if response.status == 502:
            # A never-requested upstream title can take 3s+ to generate. The
            # addon honours its latency budget by returning 502; the warmed
            # retry is representative of normal use.
            print("- meta cold-cache 502; retrying once")
            response, body, elapsed = await get(session, meta_path)
            print(f"- meta retry: {response.status} {elapsed:.3f}s ({len(body)} bytes)")
        check(response.status == 200, "meta status 200")
        check(elapsed < LIMIT, f"meta under {LIMIT:.1f}s")
        try:
            meta_payload = await response.json(content_type=None)
        except Exception:
            check(False, "meta returned JSON")
            meta_payload = {}
        meta = meta_payload.get("meta") or {}
        videos = meta.get("videos") or []
        check(meta.get("id") == title_id, "meta id matches request")
        check(meta.get("type") == "series", "meta type series")
        check(bool(videos), "meta includes episodes")

        if not videos:
            print("No episodes available; stopping stream checks.")
            return finish()

        episode_id = videos[0]["id"]
        streams_payload, _ = await timed_json(
            session, "stream", f"/hentai/stream/series/{episode_id}.json"
        )
        streams = streams_payload.get("streams") or []
        check(len(streams) >= 2, "stream returns proxy + direct entries")
        if not streams:
            return finish()

        proxy_url = streams[0].get("url") or ""
        check("/hentai/proxy/" in proxy_url, "proxy stream URL routed through /hentai/proxy")

        response, master, elapsed = await get(session, proxy_url.replace(BASE, "", 1))
        print(f"- proxy master playlist: {response.status} {elapsed:.3f}s ({len(master)} bytes)")
        check(response.status == 200, "master playlist 200")
        text = master.decode("utf-8", "replace")
        check(text.startswith("#EXTM3U"), "master playlist is HLS")
        check("octopusmanifest.org" not in text and "hentaihaven.porn" not in text,
              "master playlist URIs rewritten to proxy")

        variant = next(
            (line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")),
            "",
        )
        check(bool(variant), "master playlist has a variant")

        if variant:
            response, variant_body, _ = await get(session, variant.replace(BASE, "", 1))
            variant_text = variant_body.decode("utf-8", "replace")
            check(response.status == 200, "variant playlist 200")
            check("#EXT-X-MAP:URI=" in variant_text, "variant has fMP4 init map")
            check("hentaihaven.porn" not in variant_text, "variant URIs rewritten")

            init_uri = ""
            for line in variant_text.splitlines():
                if line.startswith("#EXT-X-MAP:URI="):
                    init_uri = line.split('URI="', 1)[1].split('"', 1)[0]
                    break
            if init_uri:
                async with session.get(
                    init_uri,
                    headers={"Range": "bytes=0-1023"},
                ) as init_response:
                    init_body = await init_response.read()
                check(init_response.status in (200, 206), "init segment fetch succeeded")
                check(init_response.headers.get("Content-Type", "").startswith("video/mp4"),
                      "init segment served as video/mp4")
                check(init_body[4:8] == b"ftyp", "init segment is fMP4")

        subtitles_payload, _ = await timed_json(
            session, "subtitles", f"/hentai/subtitles/series/{episode_id}.json"
        )
        subtitles = subtitles_payload.get("subtitles") or []
        check(bool(subtitles), "subtitles discovered from master playlist")
        if subtitles:
            sub = subtitles[0]
            check(bool(sub.get("lang")), "subtitle has language")
            async with session.get(sub["url"]) as sub_response:
                sub_body = (await sub_response.read())[:4096]
            check(sub_response.status == 200, "subtitle file 200")
            check(sub_response.headers.get("Content-Type", "").startswith("text/vtt"),
                  "subtitle served as text/vtt")
            check(b"WEBVTT" in sub_body, "subtitle body is WebVTT")

    return finish()


def finish() -> int:
    print()
    if failures:
        print(f"{len(failures)} check(s) failed")
        for item in failures:
            print(f" - {item}")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
