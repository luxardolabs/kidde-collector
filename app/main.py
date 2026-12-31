"""kidde-collector entrypoint.

Validates the environment, connects to InfluxDB, then runs the Kidde poll loop until
a SIGTERM/SIGINT triggers a graceful shutdown. Run with ``python -m app.main``.
"""

import asyncio
import contextlib
import logging
import os
import signal
import sys
from datetime import UTC, datetime

from app.collector.poller import KiddeCollector
from app.collector.session import KiddeSession
from app.core import config
from app.core.logging_config import configure_logging
from app.storage.influxdb import InfluxDBStorage

# Named, not __name__: run as `python -m app.main` this module IS `__main__`, and the
# aggregator would see that instead of where the line came from.
logger = logging.getLogger("app.main")

# Credentials are logged as a fixed mask: any characters or the exact length would narrow
# a short password to a guess. The username is an identifier, partially masked.
_CREDENTIALS = ("PASSWORD", "TOKEN")
_IDENTIFIERS = ("USERNAME",)
_CREDENTIAL_MASK = "****"


def _obscure(value: str) -> str:
    """Partially mask an identifier; fully redact values too short to partially mask."""
    if not value:
        return value
    if len(value) <= 4:
        return "*" * len(value)
    return value[:2] + "*" * (len(value) - 4) + value[-2:]


def validate_environment() -> None:
    """Log the effective config and fail fast if a required variable is missing."""
    logger.info("Environment variable settings:")
    for var, value in config.describe_settings().items():
        if value == "None":
            shown = "<unset>"
        elif any(s in var for s in _CREDENTIALS):
            shown = _CREDENTIAL_MASK if value else value
        elif any(s in var for s in _IDENTIFIERS):
            shown = _obscure(value)
        else:
            shown = value
        logger.info("  %s: %s", var, shown)

    missing = [v for v in config.REQUIRED_ENV_VARS if not os.environ.get(v)]
    if missing:
        logger.error("Missing required environment variables: %s", ", ".join(missing))
        raise ValueError("Missing required environment variables")
    config.require_http_url("Kidde API base URL", config.API_BASE_URL)


async def main() -> None:
    logger.info(
        "Welcome to Kidde Collector! Current time: %s",
        datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
    )
    logger.info("Build Version: %s", config.BUILD_VERSION)
    logger.info("Build Timestamp: %s", config.BUILD_TIMESTAMP)

    validate_environment()

    storage = InfluxDBStorage()
    await storage.connect()
    try:
        session = KiddeSession()
        try:
            await session.connect()
            await _poll_until_signalled(KiddeCollector(session, storage))
        finally:
            logger.info("Performing cleanup...")
            await session.close()
    finally:
        await storage.close()
        logger.info("Kidde Collector shutdown complete")


async def _poll_until_signalled(collector: KiddeCollector) -> None:
    """Run the poll loop until SIGTERM or SIGINT."""
    shutdown_event = asyncio.Event()

    def _handle_signal(signum: int) -> None:
        logger.info("Received signal %s, initiating graceful shutdown...", signum)
        shutdown_event.set()

    # add_signal_handler is the asyncio-correct way to catch signals on the running loop.
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # swallowed-exceptions: add_signal_handler is unavailable on some platforms (e.g.
        # Windows); there the default signal behaviour stands, which is nothing to report. (added 2026-12-20)
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _handle_signal, sig)

    logger.info("Starting Kidde Collector poll loop")
    await collector.run(shutdown_event)


if __name__ == "__main__":
    # aiohttp's own warnings quote the cookie header they could not read.
    configure_logging(
        service="kidde-collector",
        version=config.BUILD_VERSION,
        level=config.LOG_LEVEL,
        levels={"aiohttp.internal": "ERROR"},
    )
    config.flush_warnings()
    try:
        with asyncio.Runner() as runner:
            runner.run(main())
            # Everything is closed. A normal exit would still wait for a name lookup left
            # running in its thread (Kidde's DNS not answering), past Docker's 10-second
            # stop timeout, and the clean stop would end as a kill.
            logging.shutdown()
            os._exit(0)
    except (OSError, RuntimeError, ValueError) as e:
        # A configuration error (missing variable, malformed InfluxDB URL, a directory that
        # cannot be created): say which as one log record, then exit 1.
        logger.exception("Startup aborted: %s", e)
        sys.exit(1)
