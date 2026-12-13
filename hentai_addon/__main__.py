"""Entry point: ``python -m hentai_addon``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket

import aiohttp
from aiohttp import web

from . import config
from .server import create_app
from .upstream import HavenClient

log = logging.getLogger("hentai_addon")


async def run() -> None:
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    connector = aiohttp.TCPConnector(
        family=socket.AF_INET if config.FORCE_IPV4 else socket.AF_UNSPEC,
        limit=64,
        limit_per_host=16,
        ttl_dns_cache=300,
        keepalive_timeout=30,
        enable_cleanup_closed=True,
    )
    session = aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_read=None),
    )
    client = HavenClient(
        session,
        token=config.TOKEN,
        token_file=config.TOKEN_FILE,
        api_timeout=config.API_TIMEOUT,
    )

    # Warm the token and validate it against the current egress IP before
    # opening the port, so every API response is fast from the first request.
    # Only the JWT is cached; API responses never are.
    try:
        await asyncio.wait_for(client.ensure_token(), timeout=30)
        home = await asyncio.wait_for(client.api("hentai/home"), timeout=20)
        data = home.get("data") if isinstance(home, dict) else None
        if isinstance(data, dict):
            # Start upstream generation for the newest titles in the
            # background (payloads discarded) so first opens are fast.
            for item in (data.get("last") or [])[:10]:
                if isinstance(item, dict) and item.get("post_ID") is not None:
                    client.schedule_warm(str(item["post_ID"]))
    except Exception:
        log.exception("initial token warm-up failed; requests will retry on demand")

    app = create_app(client, session)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, config.HOST, config.PORT)
    await site.start()
    log.info(
        "H-Hentai listening on http://%s:%s — manifest at /hentai.json",
        config.HOST,
        config.PORT,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    refresher = asyncio.create_task(client.refresh_loop(stop))
    try:
        await stop.wait()
    finally:
        refresher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await refresher
        await runner.cleanup()
        await session.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
