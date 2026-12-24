"""The Kidde collection loop.

Each cycle authenticates (reusing cached cookies), fetches the location/device dataset,
writes it to InfluxDB, and optionally dumps the raw response. On an auth error (expired
session cookie) it clears the cached cookies so the next cycle re-authenticates.
"""

import asyncio
import contextlib
import datetime
import json
import logging
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import aiofiles

from app.collector.client import KiddeClientAuthError, KiddeLoginRejectedError
from app.collector.session import KiddeSession
from app.core import config
from app.storage.influxdb import InfluxDBStorage

logger = logging.getLogger(__name__)


def _open_owner_only(path: str, flags: int) -> int:
    """An ``open()`` opener: 0600 from creation, and best effort on a file already there."""
    fd = os.open(path, flags, 0o600)
    # swallowed-exceptions: some mounts (CIFS/NFS) refuse fchmod; the capture still
    # works, and a file created here is 0600 without it. (added 2026-12-24)
    with contextlib.suppress(OSError):
        os.fchmod(fd, 0o600)
    return fd


class KiddeCollector:
    """Polls the Kidde HomeSafe API on an interval and writes metrics to InfluxDB."""

    def __init__(self, session: KiddeSession, storage: InfluxDBStorage) -> None:
        self.session = session
        self.storage = storage
        try:
            Path(config.EXPORT_FOLDER).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.exception("Error creating export directory: %s", e)
            raise RuntimeError(f"Error creating export directory: {e}") from e
        # The export folder is a persistent volume, so a heartbeat left by the PREVIOUS
        # container would vouch for this one until it aged out: a new build that cannot log
        # in would report healthy through a deploy's smoke. Health starts unproven.
        self._heartbeat = Path(config.EXPORT_FOLDER) / config.HEARTBEAT_FILENAME
        # swallowed-exceptions: a directory this process cannot write must not stop the
        # readings. The check refuses a heartbeat it cannot write, and one that is still
        # writable is dated to the epoch here. (added 2026-12-24)
        try:
            self._heartbeat.unlink(missing_ok=True)
        except OSError as e:
            logger.exception(
                "%s is not writable, so this container reports unhealthy: %s",
                config.EXPORT_FOLDER,
                e,
            )
            with contextlib.suppress(OSError):
                os.utime(self._heartbeat, (0, 0))
        # Consecutive rejected logins, and when the next login may be tried (monotonic).
        self._login_rejections = 0
        self._login_retry_at = 0.0
        logger.info("KiddeCollector initialized")

    def _login_backoff_seconds(self) -> float:
        """The wait after the latest rejected login: doubling per rejection, capped."""
        # The exponent is bounded too: a float power overflows past 2.0**1023.
        doublings = min(self._login_rejections - 1, 32)
        return min(
            config.LOGIN_BACKOFF_BASE_SECONDS * 2.0**doublings,
            config.LOGIN_BACKOFF_MAX_SECONDS,
        )

    async def _run_cycle(self, shutdown_event: asyncio.Event) -> None:
        """Run one cycle; after a shutdown signal it gets SHUTDOWN_GRACE_SECONDS to finish.

        A cycle makes one request per location, each with its own timeout, so it can outlast
        the 10 seconds Docker waits after SIGTERM before it kills the process.
        """
        cycle = asyncio.create_task(self._collect_once())
        stop = asyncio.create_task(shutdown_event.wait())
        try:
            await asyncio.wait({cycle, stop}, return_when=asyncio.FIRST_COMPLETED)
            if not cycle.done():
                await asyncio.wait({cycle}, timeout=config.SHUTDOWN_GRACE_SECONDS)
            if cycle.done():
                await cycle
            else:
                logger.warning("Shutting down: the cycle in progress was abandoned")
        finally:
            stop.cancel()
            cycle.cancel()
            await asyncio.gather(stop, cycle, return_exceptions=True)

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Run the poll loop until the shutdown event is set."""
        while not shutdown_event.is_set():
            start_time = time.monotonic()
            logger.info("Starting processing cycle")

            try:
                await self._run_cycle(shutdown_event)
            except KiddeLoginRejectedError as e:
                self._login_rejections += 1
                delay = self._login_backoff_seconds()
                # From the cycle's start, so the cycle that is due at the end of the delay
                # makes the login rather than arriving just before it.
                self._login_retry_at = start_time + delay
                logger.exception(
                    "Kidde rejected the login (%d in a row): %s. For a 401 or 403, check "
                    "KIDDE_COLLECTOR_KIDDE_USERNAME / KIDDE_COLLECTOR_KIDDE_PASSWORD; the "
                    "next login attempt is in %.0f seconds",
                    self._login_rejections,
                    e,
                    delay,
                )
            except KiddeClientAuthError:
                logger.warning(
                    "Session expired (401/403); clearing cookies to re-login next cycle"
                )
                self.session.invalidate()
            # swallowed-exceptions: THE poll-loop resilience contract (CLAUDE.md: "the loop
            # continues despite individual failures"). One bad cycle — a Kidde outage, a
            # malformed payload — must not end the process; the next interval retries. The
            # error is logged with its traceback (the JSON line's `exception` field), so
            # nothing vanishes silently. Re-raising here would exit the collector on any
            # transient. Still true at 9a8787fde0. (added 2026-09-05) (reviewed 2026-12-20)
            except Exception as e:
                logger.exception("An error occurred: %s", e)

            elapsed = time.monotonic() - start_time
            logger.info("Processing cycle completed in %.2f seconds", elapsed)

            sleep_duration = max(0, config.FETCH_INTERVAL_SECONDS - elapsed)
            logger.info("Sleeping for %.2f seconds until next cycle", sleep_duration)
            # swallowed-exceptions: TimeoutError is the normal end of the sleep (the full
            # interval passed with no shutdown signal), not a failure; the loop runs
            # again. (added 2026-12-20)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(shutdown_event.wait(), timeout=sleep_duration)

    async def _collect_once(self) -> None:
        # After a rejected login, wait out the backoff: each attempt is a failed login
        # against the owner's account.
        wait = self._login_retry_at - time.monotonic()
        if self._login_rejections and wait > 0:
            logger.info("Login backoff: next Kidde login attempt in %.0f seconds", wait)
            return
        client = await self.session.get_client()
        if client is None:
            raise RuntimeError("Failed to create KiddeClient")
        try:
            data = await client.get_data(get_devices=True, get_events=config.GET_EVENTS)
        except KiddeClientAuthError as refused:
            if not client.fresh:
                raise
            # Not an expired session: another login would get the same answer every cycle.
            self.session.invalidate()
            raise KiddeLoginRejectedError(
                "the login succeeded, but Kidde refused its session (401/403)"
            ) from refused
        self._login_rejections = 0

        # Only a cycle that reached InfluxDB proves the collector works (app.health.check).
        if await self.storage.write_dataset(data):
            await asyncio.to_thread(self._heartbeat.touch)
        logger.info("Processed %d devices", len(data.devices or {}))

        if config.WRITE_API_DATA:
            # swallowed-exceptions: the capture is a debugging aid; a full disk or a blocked
            # path is logged and never costs the readings. (added 2026-12-24)
            try:
                await self._dump_raw(asdict(data))
            except OSError as e:
                logger.exception("Raw API capture not written: %s", e)

    async def _dump_raw(self, serializable_data: dict[str, Any]) -> None:
        current_date = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")
        json_file_name = Path(config.EXPORT_FOLDER) / f"api_data_{current_date}.jsonl"
        # Newline-delimited JSON — one compact object per cycle (parseable; date-partitioned).
        # Owner-only: it holds the home's location records, beside the session cookie.
        # blocking-io: aiofiles.open is the ASYNC file API, not pathlib.Path.open — the
        # append is awaited and never blocks the loop. Sweep matches on the method name.
        # Still true at 9a8787fde0. (added 2026-09-05) (reviewed 2026-12-20)
        async with aiofiles.open(json_file_name, "a", opener=_open_owner_only) as f:
            await f.write(json.dumps(serializable_data) + "\n")
        logger.debug("Raw API data saved to %s", json_file_name)
