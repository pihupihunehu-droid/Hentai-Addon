"""Hentai Haven transport.

`hhaven.Client` is a typed wrapper around the upstream JSON API, but it opens a
fresh ``aiohttp.ClientSession`` for *every* request. That costs a TLS
handshake per call (0.5-2.5s here) and occasionally trips Cloudflare's 403s.

This module subclasses the library client and replaces only the transport with
one long-lived, pooled session. Everything else (endpoint paths, warden body,
exception mapping) still comes from hhaven.

Only the authentication token is kept in memory / on disk. API responses are
never cached.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from typing import Any, Mapping

import aiohttp
import hhaven
from hhaven import exceptions, utility

from . import config

log = logging.getLogger(__name__)

TOKEN_REFRESH_MARGIN = 24 * 60 * 60  # refresh a day before the JWT expires


def jwt_expiry(token: str | None) -> int | None:
    """Return the ``exp`` claim of a JWT, or None when it cannot be read."""
    if not token or token.count(".") < 2:
        return None
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        exp = data.get("exp")
        return int(exp) if exp else None
    except Exception:
        return None


class HavenClient(hhaven.Client):
    """Pooled hhaven client with token reuse and single-flight refresh."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        token: str | None = None,
        token_file: str | os.PathLike[str] | None = None,
        api_timeout: float = config.API_TIMEOUT,
    ) -> None:
        super().__init__(token=None, cache=None, debug=False)
        # hhaven keeps headers on the class; give this instance its own copy so
        # a token set here can never leak into another process/instance.
        self._default_headers = {**hhaven.Client._default_headers, "warden": ""}
        self._session = session
        self._api_timeout = aiohttp.ClientTimeout(total=api_timeout)
        self._token_file = str(token_file or config.TOKEN_FILE)
        self._token_lock = asyncio.Lock()
        self._warming: set[str] = set()
        self._warm_tasks: set[asyncio.Task[None]] = set()
        self._warm_sem = asyncio.Semaphore(3)
        if token:
            self.token = token
        self._built = True

    @property
    def session(self) -> aiohttp.ClientSession:
        return self._session

    # ------------------------------------------------------------------ auth
    @property
    def token_ready(self) -> bool:
        return bool(self.token)

    def _read_token_file(self) -> str | None:
        if not self._token_file:
            return None
        try:
            with open(self._token_file, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            return value or None
        except FileNotFoundError:
            return None
        except OSError as exc:
            log.warning("could not read token file: %s", exc)
            return None

    def _write_token_file(self, token: str) -> None:
        if not self._token_file:
            return
        try:
            path = os.path.abspath(self._token_file)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(token)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("could not persist token file: %s", exc)

    async def ensure_token(self, force: bool = False) -> str:
        """Return a usable token, obtaining/refreshing it once at most."""
        async with self._token_lock:
            if not self.token:
                self.token = config.TOKEN or self._read_token_file()

            if not force and self.token:
                exp = jwt_expiry(self.token)
                if exp is None or exp - time.time() > TOKEN_REFRESH_MARGIN:
                    return self.token

            started = time.perf_counter()
            try:
                token = await self.get_new_token(apply=True)
                self._write_token_file(token)
                log.info(
                    "obtained HHaven token in %.2fs (expires %s)",
                    time.perf_counter() - started,
                    time.strftime(
                        "%Y-%m-%d",
                        time.gmtime(jwt_expiry(token) or 0),
                    )
                    if jwt_expiry(token)
                    else "unknown",
                )
                return token
            except Exception:
                if self.token and not force:
                    log.warning("token refresh failed; using existing token", exc_info=True)
                    return self.token
                raise

    # ------------------------------------------------------------- transport
    async def _request(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
        data: Mapping[str, Any] | None = None,
        disable_logging: bool = True,
    ) -> Mapping[str, Any]:
        session = self._session
        if session is None or session.closed:
            raise exceptions.HHavenException("HTTP session is not available", 503)

        request_headers = dict(self._default_headers)
        if headers:
            request_headers.update(headers)

        try:
            async with session.request(
                method=method,
                url=self._BASE_API_URL + path,
                headers=request_headers,
                data=data,
                timeout=self._api_timeout,
            ) as response:
                raw = await response.read()
                try:
                    payload = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    raise exceptions.HHavenException(
                        f"upstream returned invalid JSON ({response.status})",
                        response.status,
                    ) from None

                status = utility.get_status_from_response(payload) or response.status
                if not str(status).startswith("2"):
                    utility.raise_for_status(int(status))
                return payload
        except asyncio.TimeoutError:
            raise exceptions.HHavenException("upstream API timed out", 504) from None
        except aiohttp.ClientError as exc:
            raise exceptions.HHavenException(f"upstream API error: {exc}", 502) from exc

    async def _delayed_get(self, path: str, delay: float) -> Mapping[str, Any]:
        await asyncio.sleep(delay)
        return await self._request("GET", path, disable_logging=True)

    async def _hedged_get(
        self, path: str, *, deadline: float = config.API_DEADLINE, stagger: float = 1.0
    ) -> Mapping[str, Any]:
        """GET with one staggered duplicate to cut the slow-latency tail.

        Most calls finish in under a second and are never duplicated. When the
        first attempt is still pending after ``stagger`` seconds, a second
        identical request starts on the pooled session; the first successful
        answer wins. The hard ``deadline`` keeps the addon below 3s even when
        the upstream stalls.
        """
        loop = asyncio.get_running_loop()
        end = loop.time() + deadline
        tasks = [
            asyncio.create_task(self._request("GET", path, disable_logging=True)),
            asyncio.create_task(self._delayed_get(path, stagger)),
        ]
        try:
            done, pending = await asyncio.wait(
                set(tasks),
                timeout=min(stagger, deadline),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                done, pending = await asyncio.wait(
                    set(tasks),
                    timeout=max(0.0, end - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if not done:
                raise exceptions.HHavenException("upstream API timed out", 504)

            for task in done:
                try:
                    return task.result()
                except exceptions.HHavenException as exc:
                    if exc.status in (401, 403, 502):
                        raise
                    last_error = exc
                    if not pending:
                        raise
            if pending:
                done, _ = await asyncio.wait(
                    set(pending),
                    timeout=max(0.0, end - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if done:
                    return done.pop().result()
            raise last_error
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def api(
        self, path: str, *, retry: bool = True, deadline: float = config.API_DEADLINE
    ) -> Mapping[str, Any]:
        """GET an upstream path with tail hedging and one token refresh.

        One ``deadline`` budget covers the first attempt, any token refresh,
        and the retry, so a 403 mid-request can never push the addon over
        its 3s contract (the retry must honour the remaining time, not a
        fresh per-attempt timeout).
        """
        loop = asyncio.get_running_loop()
        end = loop.time() + deadline
        await self.ensure_token()
        try:
            return await self._hedged_get(
                path, deadline=max(0.05, end - loop.time())
            )
        except exceptions.HHavenException as exc:
            if not (retry and exc.status in (401, 403, 502)):
                raise
            remaining = end - loop.time()
            if remaining <= 0.15:
                raise
            log.info("upstream returned %s; refreshing token once", exc.status)
            try:
                await asyncio.wait_for(
                    self.ensure_token(force=True), timeout=remaining
                )
            except asyncio.TimeoutError:
                raise exceptions.HHavenException(
                    "upstream API timed out", 504
                ) from None
            remaining = end - loop.time()
            if remaining <= 0.05:
                raise exceptions.HHavenException("upstream API timed out", 504)
            return await self._hedged_get(path, deadline=remaining)

    # --------------------------------------------------------------- upkeep
    def schedule_warm(self, post_id: str) -> None:
        """Warm upstream generation for a title in the background.

        ``hentai/{id}`` is generated upstream on first sight (2.7-7s); a
        user-facing request holds the 3s contract by failing fast, and the
        upstream finishes/caches the title afterwards. This helper holds a
        background request open until upstream answers so the *next* user
        request is fast. The payload is discarded — nothing is cached or
        served from here, and user requests always fetch live. The set only
        de-duplicates in-flight warm-ups.
        """
        pid = str(post_id)
        if pid in self._warming:
            return
        self._warming.add(pid)
        task = asyncio.create_task(self._warm(pid))
        self._warm_tasks.add(task)
        task.add_done_callback(self._warm_tasks.discard)

    async def _warm(self, post_id: str) -> None:
        try:
            async with self._warm_sem:
                await self.ensure_token()
                try:
                    await self._request("GET", f"hentai/{post_id}", disable_logging=True)
                except exceptions.HHavenException as exc:
                    if exc.status in (401, 403, 502):
                        await self.ensure_token(force=True)
                        await self._request(
                            "GET", f"hentai/{post_id}", disable_logging=True
                        )
                    else:
                        raise
                log.debug("warmed upstream title %s", post_id)
        except Exception:
            log.debug("upstream warm-up for %s failed", post_id, exc_info=True)
        finally:
            self._warming.discard(post_id)

    async def refresh_loop(self, stop: asyncio.Event) -> None:
        """Refresh the JWT in the background before it expires."""
        while not stop.is_set():
            try:
                exp = jwt_expiry(self.token)
                if exp and exp - time.time() < TOKEN_REFRESH_MARGIN:
                    await self.ensure_token(force=True)
            except Exception:
                log.warning("background token refresh failed", exc_info=True)
            try:
                await asyncio.wait_for(stop.wait(), timeout=6 * 60 * 60)
            except asyncio.TimeoutError:
                continue
