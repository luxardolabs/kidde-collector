"""InfluxDB storage for kidde-collector.

Uses the asyncio-native ``InfluxDBClientAsync`` (aiohttp) — the fleet ingestion
standard: one client per process, opened inside the running loop in ``connect()``,
and every poll cycle's points handed to a single awaited ``write`` (the poll cycle IS
the batch). No background Rx thread, no buffer to flush. This same v2 ``/api/v2/write``
path works against InfluxDB 2.x today and 3.x later.

Each device becomes one main point in the ``kidde_collector_device`` measurement:

    tags   : id, serial_number, location_id, location_label, label
    fields : an ``online`` liveness flag; every scalar device attribute; plus per-metric
             ``{name}_value`` / ``{name}_status`` for the air-quality panel
             (iaq_temperature, humidity, hpa, tvoc, iaq, co2). Offline devices write only
             the liveness fields (see app.core.config OFFLINE_FLAGS / LIVENESS_FIELDS)
             and an alarm that is active, or that has just ended.
"""

import asyncio
import logging
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from influxdb_client import Point
from influxdb_client.client.exceptions import InfluxDBError
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync
from influxdb_client.client.write_api_async import WriteApiAsync

from app.collector.client import KiddeDataset
from app.core import config
from app.storage.active_alarms import ActiveAlarms

logger = logging.getLogger(__name__)

# From the first quote to the last, or to the end of a message that was cut short.
_QUOTED_LINES = re.compile(r"'(?:.*'|.*)", re.DOTALL)


def _age_seconds(timestamp: Any) -> float | None:
    """Seconds since an ISO-8601 timestamp, or None if unparseable.

    Kidde returns ISO-8601 with a trailing ``Z`` and up to nanosecond precision (which
    ``datetime.fromisoformat`` can't take), so fractional seconds are truncated to
    microseconds. Used to emit numeric ages (last_seen, last_test_time) so a dashboard can
    color cells by staleness — a string timestamp can't be threshold-colored, and the
    InfluxDB point time can't either since offline devices still get a liveness write each cycle.
    """
    if not isinstance(timestamp, str):
        return None
    try:
        ts = re.sub(r"(\.\d{6})\d+", r"\1", timestamp.replace("Z", "+00:00"))
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return max(0.0, (datetime.now(UTC) - dt).total_seconds())
    # swallowed-exceptions: an unparseable/absent timestamp is a DATA condition, not an
    # error — None means "no freshness known" and the caller omits the field. The catch
    # names only the parse failures that can occur here.
    # Still true at 9a8787fde0. (added 2026-09-05) (reviewed 2026-12-20)
    except ValueError, TypeError, AttributeError:
        return None


def _response_error_text(error: InfluxDBError) -> str:
    """The status, the reason and InfluxDB's own message of a failed request.

    Never the error's text, which holds every response header (a proxy's cookie) and the raw
    body. InfluxDB's message quotes a line it cannot parse, and that line holds a detector's
    label and serial number, so the quoted part is cut and the reason after it kept. A body
    that is not InfluxDB's JSON (a proxy's page) is left out. A gateway can quote the request's
    Authorization header back, so the token is masked.
    """
    response = getattr(error, "response", None)
    if response is None:
        return str(error.message)
    text = f"{response.status} {response.reason or ''}".rstrip()
    message = error.message
    if not isinstance(message, str) or message in (response.data, response.reason):
        return text
    message = _QUOTED_LINES.sub("'...'", message)
    if config.INFLUXDB_TOKEN:
        message = message.replace(config.INFLUXDB_TOKEN, "****")
    return f"{text}: {message}"


# InfluxDB refuses a whole batch for one key (the measurement, the tags and a field name) over
# 65,535 bytes. Each half is held to a quarter of that, since escaping can double it.
_MAX_TAG_BYTES = _MAX_FIELD_NAME_BYTES = 16_000


def _size(text: object) -> int:
    return len(str(text).encode(errors="surrogatepass"))


def _storable(value: Any) -> bool:
    """Whether a value is null, or one InfluxDB can store: the client drops an infinite or
    not-a-number field without a word."""
    if value is None or isinstance(value, (bool, str)):
        return True
    try:
        return isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:  # an integer past the largest float
        return False


def _is_number_or_null(value: Any) -> bool:
    return _storable(value) and not isinstance(value, (bool, str))


def _is_offline(device: dict[str, Any]) -> bool:
    """Whether a flag says so. Text is no flag: "false" would read as true."""
    return any(device.get(flag) in (True, 1) for flag in config.OFFLINE_FLAGS)


def _active_alarms(device: dict[str, Any]) -> set[str]:
    """The names of the alarms a record says are sounding."""
    return {key for key, value in device.items() if _is_alarm(key) and _is_yes(value)}


def _is_alarm(name: str) -> bool:
    return "alarm" in name or name == config.SMOKE_STATE_FIELD


def _is_yes(value: Any) -> bool:
    return value in (True, 1)


def _is_no(value: Any) -> bool:
    return value in (False, 0)


def _kind(value: Any) -> str:
    """What sort of value it is, in the words of the log."""
    if isinstance(value, bool):
        return "yes/no"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list):
        return "list"
    return "nothing" if value is None else "object"


def _shape(value: Any) -> str:
    """A refused value's type and, for an object, its keys and theirs. Never its content."""
    if not isinstance(value, dict) or not value:
        return _kind(value)
    keys = sorted(value)
    parts = [f"{key[:30]} {_kind(value[key])}" for key in keys[:8]]
    return f"object ({', '.join(parts + ['...'] * (len(keys) > 8))})"


def _names_no_reading(metric: dict[str, Any]) -> bool:
    """Whether a metric has no value and nothing that could be one under another name."""
    return "value" not in metric and all(
        part is None or isinstance(part, str) for part in metric.values()
    )


def _unreadable_fields(device: dict[str, Any]) -> set[str]:
    """The names of a record's flags, alarms and readings that hold no value to store.

    Left out of the points, one costs itself alone: written as it came, it would vanish, or
    make InfluxDB refuse the device's whole line for its type. Of an offline device only the
    fields its liveness point is made of are looked at: its readings are not stored.

    A metric sent without its value is no reading, as a null one is: an online detector has no
    air-quality score for minutes at a time. One that holds a number under another name is a
    reading this collector cannot find, and is named.
    """
    names: set[str] = set(device)
    liveness_only = config.SKIP_OFFLINE_MEASUREMENTS and _is_offline(device)
    if liveness_only:
        stored = {*config.OFFLINE_FLAGS, *config.LIVENESS_FIELDS, "last_test_time"}
        names = {name for name in names if name in stored or _is_alarm(name)}
    unreadable = set()
    for key in names:
        value = device[key]
        if key in config.OFFLINE_FLAGS:
            readable = value is None or value in (True, False)
        elif key in config.NESTED_ITEMS and isinstance(value, dict):
            readable = _names_no_reading(value) or (
                "value" in value
                and _is_number_or_null(value["value"])
                and _storable(value.get("status"))
            )
        elif key in config.NESTED_ITEMS:
            # A plain number is the metric's value; a word is no reading of it.
            readable = _is_number_or_null(value)
        elif key in config.READING_FIELDS or "alarm" in key:
            # An empty list or object holds no alarm to lose.
            readable = value in ([], {}) or (
                _storable(value)
                and not isinstance(value, str)
                # An offline detector's alarm is stored as the yes/no it stands for.
                and not (
                    liveness_only
                    and _is_alarm(key)
                    and value is not None
                    and not (_is_yes(value) or _is_no(value))
                )
            )
        elif key in config.WORD_FIELDS:
            readable = _storable(value)
        else:
            readable = _storable(value) or not isinstance(value, (int, float))
        if not readable or _size(key) > _MAX_FIELD_NAME_BYTES:
            unreadable.add(key)
    return unreadable


def _require_writable(point: Point) -> None:
    """Raise ValueError if line protocol cannot carry the point.

    One such point makes the client, or the server, refuse the whole cycle's batch.
    """
    if sum(_size(value) for value in point._tags.values()) > _MAX_TAG_BYTES:
        raise ValueError("its labels and ids are too long for InfluxDB")
    for name in point._fields:
        if not name or "\\" in name:
            raise ValueError("a field name is empty or holds a backslash")
    # Raises on a value of an unsupported type, and on text that has no UTF-8 form.
    point.to_line_protocol().encode()


class InfluxDBStorage:
    """Async InfluxDB writer. Validate in ``__init__``, open in ``connect()``."""

    def __init__(self) -> None:
        url, token, org, bucket = (
            config.INFLUXDB_URL,
            config.INFLUXDB_TOKEN,
            config.INFLUXDB_ORG,
            config.INFLUXDB_BUCKET,
        )
        if not (url and token and org and bucket):
            raise ValueError(
                "Missing required InfluxDB parameter (url/token/org/bucket)"
            )
        config.require_http_url("InfluxDB URL", url)

        self.url: str = url
        self.token: str = token
        self.bucket: str = bucket
        self.org: str = org
        self.client: InfluxDBClientAsync | None = None
        self.write_api: WriteApiAsync | None = None
        self._alarms = ActiveAlarms(Path(config.EXPORT_FOLDER) / ".active_alarms.json")

    async def connect(self) -> None:
        """Open the async InfluxDB connection and fail fast if unreachable.

        ``ping()`` is unauthenticated, so it only proves the server is reachable and
        healthy — auth/bucket problems surface on the first write (see ``_log_write_error``)
        and are logged loudly but NOT fatal, so a transient blip doesn't crash-loop the
        collector.
        """
        await asyncio.to_thread(self._alarms.load)
        self.client = InfluxDBClientAsync(
            url=self.url, token=self.token, org=self.org, enable_gzip=True
        )
        answer = "not healthy"
        try:
            healthy = await self.client.ping()
        except InfluxDBError as e:
            healthy = False
            answer = _response_error_text(e)
        except Exception as e:
            await self._close_client()
            # One record, traceback attached: a multi-line banner is six separate JSON lines.
            logger.exception(
                "InfluxDB connection failed: could not reach %s (%s: %s). Verify InfluxDB "
                "is running, the URL/port are correct, and reachable.",
                config.redact_url(self.url),
                type(e).__name__,
                e,
            )
            raise SystemExit(1) from None

        if not healthy:
            await self._close_client()
            logger.error(
                "InfluxDB health check failed: %s answered %s. Verify the URL is the "
                "InfluxDB server's own address and that it is healthy.",
                config.redact_url(self.url),
                answer,
            )
            raise SystemExit(1)

        self.write_api = self.client.write_api()
        try:
            version = await self.client.version()
            logger.info("Connected to InfluxDB (server %s)", version)
        # swallowed-exceptions: the server version is cosmetic log detail. ping() already
        # succeeded above (that is the real health gate), so a version() failure must not
        # abort a working connection — we just log without the version.
        # Still true at 9a8787fde0. (added 2026-09-05) (reviewed 2026-12-20)
        except Exception:
            logger.info("Connected to InfluxDB")

    async def _close_client(self) -> None:
        if self.client is not None:
            # swallowed-exceptions: teardown path. A close failure must not mask the reason
            # we are shutting down (re-raising here would replace the real shutdown cause
            # with a socket error), so it is recorded at warning level instead of re-raised.
            # The client is dropped either way.
            # Still true at 9a8787fde0. (added 2026-09-05) (reviewed 2026-12-20)
            try:
                await self.client.close()
            except Exception as e:
                logger.warning("Error closing the InfluxDB client: %s", e)
            self.client = None
            self.write_api = None

    async def write_dataset(self, data: KiddeDataset) -> bool:
        """Write every device in the dataset — one awaited batch for the poll cycle.

        Returns whether EVERY device's points reached InfluxDB (the health heartbeat's
        proof); an account with no devices has nothing to write and counts as reached. A
        malformed device record costs that device alone: the others are still written, and
        the cycle reports not-landed so a detector cannot go unwritten behind a green check.
        An incomplete dataset is written and reported not-landed for the same reason.
        """
        if not data.devices:
            logger.debug("No devices in dataset; nothing to write")
            return data.complete

        points: list[Point] = []
        skipped = 0
        all_active: dict[str, set[str]] = {}
        all_ended: dict[str, set[str]] = {}
        for device_id, device in data.devices.items():
            try:
                unreadable = _unreadable_fields(device)
                readable = {k: v for k, v in device.items() if k not in unreadable}
                active = _active_alarms(readable)
                ended = {
                    name
                    for name in self._alarms.of(device_id)
                    if _is_no(readable.get(name))
                }
                device_points = self._device_points(
                    readable,
                    self._location_label(data, device),
                    online_known=unreadable.isdisjoint(config.OFFLINE_FLAGS),
                    offline_alarms={name: name in active for name in active | ended},
                )
                for point in device_points:
                    _require_writable(point)
                points.extend(device_points)
                all_active[str(device_id)] = active
                all_ended[str(device_id)] = ended
                if unreadable:
                    skipped += 1
                    logger.error(
                        "Device %s: %s not stored, Kidde sent no usable value (%s)",
                        device_id,
                        ", ".join(sorted(name[:60] for name in unreadable)),
                        "; ".join(
                            f"{name[:60]}: {_shape(device[name])}"
                            for name in sorted(unreadable)
                        ),
                    )
            # swallowed-exceptions: one malformed record (an API change, a new device type
            # without a serial) is logged and skipped so the other detectors are still
            # written; the False return keeps the heartbeat from vouching for the cycle. (added 2026-10-22)
            except (
                ArithmeticError,
                KeyError,
                RecursionError,
                TypeError,
                ValueError,
            ) as e:
                skipped += 1
                logger.exception(
                    "Device %s not written: malformed record (%s: %s)",
                    device_id,
                    type(e).__name__,
                    e,
                )
        # Remembered before the write: a process stopped during it may have stored them.
        self._alarms.add(all_active)
        await asyncio.to_thread(self._alarms.save)
        landed = await self._write(points)
        if landed:
            # An end that may not have been stored is written again on the next cycle.
            self._alarms.end(all_ended)
        self._alarms.forget_others(
            {str(device_id) for device_id in data.devices}, complete=data.complete
        )
        await asyncio.to_thread(self._alarms.save)
        return landed and data.complete and not skipped

    async def _write(self, points: list[Point]) -> bool:
        """Write the cycle's points in a single awaited request; return whether they landed.

        A 422 is NOT landed. InfluxDB answers a field type conflict (one value bool or str
        where earlier writes stored a number) by dropping every LINE that carries the field,
        a detector's smoke_alarm and online with it, and keeps the stored type, so the drop
        repeats each cycle. The heartbeat is touched only for a cycle that fully landed.

        Nor is a 2xx other than InfluxDB's own 204 (or 201), for which the client returns
        False: InfluxDB's web UI and a sign-in proxy answer 200 to a write they discard.
        """
        if self.write_api is None:
            return False
        if not points:
            return True
        try:
            if logger.isEnabledFor(logging.DEBUG):
                for point in points:
                    logger.debug("Writing point: %s", point.to_line_protocol())
            if not await self.write_api.write(
                bucket=self.bucket, org=self.org, record=points
            ):
                logger.error(
                    "InfluxDB did not acknowledge the write, so nothing was stored: %s "
                    "answered like a web page. KIDDE_COLLECTOR_INFLUXDB_URL must be the "
                    "server's API address, not a page of its web UI or a sign-in proxy.",
                    config.redact_url(self.url),
                )
                return False
            logger.debug("Wrote %d points to InfluxDB", len(points))
        except InfluxDBError as e:
            self._log_write_error(e, points)
            return False
        # swallowed-exceptions: a failed write is logged with its traceback and the cycle ends;
        # the poll loop retries on the next interval. This collector is a sampler, not a
        # ledger — points are re-derived every cycle, so a dropped batch self-heals rather
        # than being lost data needing a retry queue. InfluxDBError (auth/bucket) is handled
        # above with actionable guidance; this arm is the transport/unknown catch-all. (added 2026-10-10)
        except Exception as e:
            logger.exception("Error writing to InfluxDB: %s", e)
            return False
        return True

    @staticmethod
    def _log_write_error(error: InfluxDBError, points: list[Point]) -> None:
        """Log an InfluxDB write failure with actionable guidance.

        A field type conflict is logged by the names of the written fields InfluxDB's message
        mentions; any other failure by ``_response_error_text``, never by the error's own text.
        """
        status = getattr(getattr(error, "response", None), "status", None)
        conflicting = sorted(
            {
                name
                for point in points
                for name in point._fields
                if f'input field "{name}"' in str(error.message)
            }
        )
        if status == 401:
            logger.error(
                "InfluxDB rejected the write (401 Unauthorized) — check that the token has "
                "write access to the bucket/org."
            )
        elif status == 404:
            logger.error(
                "InfluxDB write failed (404 Not Found) — bucket or org does not exist."
            )
        elif status == 422 and conflicting:
            logger.error(
                "InfluxDB rejected whole points on a field type conflict (field %s): every "
                "line carrying it was dropped, so those devices went unwritten this cycle.",
                ", ".join(conflicting),
            )
        else:
            logger.error("InfluxDB write failed: %s", _response_error_text(error))

    async def close(self) -> None:
        """Release the aiohttp session on shutdown (no background buffer to flush)."""
        await self._close_client()

    @staticmethod
    def _location_label(data: KiddeDataset, device: dict[str, Any]) -> Any:
        """The label of the device's location. Locations are keyed by integer id, and a
        device may carry the same id as text."""
        location_id = device["location_id"]
        if isinstance(location_id, str) and location_id.isdecimal():
            location_id = int(location_id)
        return data.locations.get(location_id, {}).get("label", "")

    @staticmethod
    def _device_points(
        device: dict[str, Any],
        location_label: str,
        *,
        online_known: bool = True,
        offline_alarms: Mapping[str, bool] = MappingProxyType({}),
    ) -> list[Point]:
        """Build the points for one device.

        Every device gets an ``online`` liveness field (derived from Kidde's lost/offline/
        contact_lost flags) and numeric ages for last_seen / last_test_time. An ONLINE
        device writes its full main point (all scalar fields) plus the nested value/status
        metric points. An OFFLINE device (when SKIP_OFFLINE_MEASUREMENTS is set) writes ONLY
        a liveness point — no environmental measurements — so Kidde's frozen last-known
        readings don't draw static lines; the trends gap out instead. Beside it go the
        ``offline_alarms``: an alarm that is active, and once more when it ends, because a
        dashboard shows the last value stored. A quiet alarm is left out, since it would claim
        safety for a detector nobody can reach. They share a line of their own, so that one
        InfluxDB refuses for its type never costs the detector its liveness.

        Numeric fields are written as float so a field Kidde reports as int on some devices
        and float on others (e.g. ``accuracy``) keeps one consistent InfluxDB type — a
        mismatch makes InfluxDB reject the whole point. Booleans (``int`` subclasses in
        Python) and strings are written as-is.

        ``online`` is left out when a flag it comes from could not be read, unless another
        says the device is offline.
        """

        def _tag(value: Any) -> str | None:
            # Line protocol cannot carry a trailing backslash: it escapes the separator
            # after it, so the server would store the label "Hall\" as "Hall ". A null
            # stays None, which Point.tag omits (never the string "None").
            return None if value is None else str(value).rstrip("\\")

        def _tagged() -> Point:
            return (
                Point(config.MEASUREMENT_DEVICE)
                .tag("id", _tag(device["id"]))
                .tag("serial_number", _tag(device["serial_number"]))
                .tag("location_id", _tag(device["location_id"]))
                .tag("location_label", _tag(location_label))
                .tag("label", _tag(device["label"]))
            )

        def _num(value: Any) -> Any:
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return float(value)
            return value

        # One timestamp for all of a device's points this cycle, so the main point and
        # its nested metric points reliably land on the same row (don't rely on the
        # server assigning a single write-time).
        now = datetime.now(UTC)
        online = not _is_offline(device)
        main_point = _tagged().time(now)
        if online_known or not online:
            main_point = main_point.field("online", online)

        seen_age = _age_seconds(device.get("last_seen"))
        if seen_age is not None:
            main_point = main_point.field("last_seen_age_seconds", seen_age)

        test_age = _age_seconds(device.get("last_test_time"))
        if test_age is not None:
            main_point = main_point.field("last_test_time_age_seconds", test_age)

        if not online and config.SKIP_OFFLINE_MEASUREMENTS:
            # Liveness only — no environmental measurements for an unresponsive device.
            for key in config.LIVENESS_FIELDS:
                value = device.get(key)
                if isinstance(value, (int, float, bool, str)):
                    main_point = main_point.field(key, _num(value))
            if not offline_alarms:
                return [main_point]
            alarm_point = _tagged().time(now)
            for name, active in offline_alarms.items():
                alarm_point = alarm_point.field(name, active)
            return [main_point, alarm_point]

        for key, value in device.items():
            # `time` is InfluxDB's name for the point's own time: a field cannot carry it.
            if key == "time" or key in config.NESTED_ITEMS:
                continue
            if isinstance(value, (int, float, bool, str)):
                main_point = main_point.field(key, _num(value))

        points = [main_point]
        for item in config.NESTED_ITEMS:
            nested = device.get(item)
            if isinstance(nested, (int, float)):
                nested = {"value": nested}
            if isinstance(nested, dict) and "value" in nested:
                points.append(
                    _tagged()
                    .time(now)
                    .field(f"{item}_value", _num(nested["value"]))
                    .field(f"{item}_status", nested.get("status"))
                )
        return points
