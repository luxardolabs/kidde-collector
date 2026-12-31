"""An InfluxDB failure is logged with InfluxDB's own message, in JSON and text lines.

A real rejection from InfluxDBClientAsync raises an ApiException whose text is the status,
every response header and the raw body. The operator needs the status and InfluxDB's reason;
a proxy's cookie and the rejected line, which holds a detector's label and serial number,
stay out of the log. The exception's `.response` wraps the live aiohttp ClientResponse, an
object graph holding a reference cycle, which the logging module must read without failing.
"""

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from influxdb_client import Point
from influxdb_client.client.exceptions import InfluxDBError
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync

from app.core import config
from app.core.logging_config import JsonFormatter, TextFormatter
from app.storage.influxdb import InfluxDBStorage, _response_error_text

INFLUX_MESSAGE = "unable to parse 'kidde_collector_device x=': missing field value"


CONFLICT_MESSAGE = (
    'partial write: field type conflict: input field "x" on measurement '
    '"kidde_collector_device" is type float, already exists as type boolean dropped=1'
)
PROXY_COOKIE = "proxy-session-value"
PAGE_TEXT = "signed in as someone"
JSON_LINES = JsonFormatter(service="kidde-collector", version="t")


class _Influx400(BaseHTTPRequestHandler):
    status = 400
    message = INFLUX_MESSAGE

    def body(self) -> bytes:
        return json.dumps({"code": "invalid", "message": self.message}).encode()

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.do_GET()

    def do_GET(self) -> None:
        body = self.body()
        self.send_response(self.status)
        self.send_header("Set-Cookie", f"proxy={PROXY_COOKIE}")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class _Influx422(_Influx400):
    status = 422
    message = CONFLICT_MESSAGE


class _Proxy502(_Influx400):
    """A proxy in front of InfluxDB answers with a page of its own, not InfluxDB's JSON."""

    status = 502

    def body(self) -> bytes:
        return f"<html>{PAGE_TEXT}</html>".encode()


@pytest.fixture
def influx_url(request: pytest.FixtureRequest) -> Iterator[str]:
    srv = HTTPServer(("127.0.0.1", 0), getattr(request, "param", _Influx400))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def _while_client_open(url: str, use: Callable[[InfluxDBError], str]) -> str:
    """Make a real write fail and log it while the client is still open, as kidde's
    long-lived `InfluxDBStorage` client is when `_write`'s except arm logs."""

    async def run() -> str:
        client = InfluxDBClientAsync(url=url, token="t", org="o", enable_gzip=True)
        try:
            await client.write_api().write(
                bucket="b",
                org="o",
                record=[Point("kidde_collector_device").field("x", 1)],
            )
        except InfluxDBError as e:
            return use(e)
        finally:
            await client.close()
        raise AssertionError("the fake InfluxDB accepted the write")

    return asyncio.run(run())


def _formatted(formatter: logging.Formatter, call: Callable[[], None]) -> str:
    out: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            out.append(self.format(record))

    lg = logging.getLogger("app.storage.influxdb")
    h = _Cap()
    h.setFormatter(formatter)
    lg.addHandler(h)
    try:
        call()
    finally:
        lg.removeHandler(h)
    return "\n".join(out)


@pytest.mark.parametrize(
    "formatter",
    [JsonFormatter(service="kidde-collector", version="t"), TextFormatter()],
    ids=["json", "text"],
)
def test_influx_write_failure_line_keeps_influxdbs_message(
    influx_url: str, formatter: logging.Formatter
) -> None:
    line = _while_client_open(
        influx_url,
        lambda err: _formatted(
            formatter, lambda: InfluxDBStorage._log_write_error(err, [])
        ),
    )
    assert "withheld" not in line, line
    assert "missing field value" in line, line
    assert "400" in line, line
    assert "kidde_collector_device x=" not in line, line  # the rejected line itself
    assert PROXY_COOKIE not in line, line


@pytest.mark.parametrize("influx_url", [_Proxy502], indirect=True)
def test_a_proxys_page_is_logged_by_its_status_alone(influx_url: str) -> None:
    line = _while_client_open(
        influx_url,
        lambda err: _formatted(
            JSON_LINES, lambda: InfluxDBStorage._log_write_error(err, [])
        ),
    )
    assert json.loads(line)["message"] == "InfluxDB write failed: 502 Bad Gateway"


@pytest.mark.parametrize(
    ("message", "logged"),
    [
        (
            "unable to parse 'm,label=Kid\\'s\\ Room x=': missing field value",
            "unable to parse '...': missing field value",
        ),
        (
            "unable to parse 'm,label=A x=': bad\nunable to parse 'm,label=B x=': bad",
            "unable to parse '...': bad",
        ),
        ("unable to parse 'm,label=Hall x=", "unable to parse '...'"),
        ("points beyond retention policy dropped=1",) * 2,
    ],
    ids=["quote-in-label", "several-lines", "cut-short", "nothing-quoted"],
)
def test_the_rejected_lines_are_cut_from_influxdbs_message(
    message: str, logged: str
) -> None:
    class _Response:
        status, reason = 400, "Bad Request"
        data = json.dumps({"message": message}).encode()

        def getheaders(self) -> dict[str, str]:
            return {}

        def getheader(self, _name: str, default: str | None = None) -> str | None:
            return default

    assert (
        _response_error_text(InfluxDBError(response=_Response()))
        == f"400 Bad Request: {logged}"
    )


def test_an_error_with_no_response_is_logged_by_its_message() -> None:
    assert _response_error_text(InfluxDBError(message="no route")) == "no route"


@pytest.mark.parametrize("influx_url", [_Proxy502], indirect=True)
def test_a_refused_startup_ping_logs_no_response_header_or_body(
    influx_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "INFLUXDB_URL", influx_url)
    monkeypatch.setattr(config, "INFLUXDB_TOKEN", "t")
    monkeypatch.setattr(config, "INFLUXDB_ORG", "o")
    monkeypatch.setattr(config, "INFLUXDB_BUCKET", "b")

    def connect() -> None:
        with pytest.raises(SystemExit):
            asyncio.run(InfluxDBStorage().connect())

    line = _formatted(JSON_LINES, connect)
    assert "502 Bad Gateway" in line, line
    assert PROXY_COOKIE not in line, line
    assert PAGE_TEXT not in line, line


@pytest.mark.parametrize("influx_url", [_Influx422], indirect=True)
def test_a_type_conflict_line_names_the_field_and_no_response_header(
    influx_url: str,
) -> None:
    """A proxy in front of InfluxDB can set a cookie on the 422; it never reaches the log."""

    def log(err: InfluxDBError) -> str:
        assert PROXY_COOKIE in str(err)  # the error's own text does hold it
        return _formatted(
            JsonFormatter(service="kidde-collector", version="t"),
            lambda: InfluxDBStorage._log_write_error(
                err, [Point("kidde_collector_device").field("x", 1)]
            ),
        )

    line = _while_client_open(influx_url, log)
    assert "(field x)" in line, line
    assert PROXY_COOKIE not in line, line


def test_an_influx_error_handed_to_the_logger_keeps_its_status_and_no_response(
    influx_url: str,
) -> None:
    """The error's own text holds the response's headers and body; the line names the type,
    the status and where it was raised."""
    logger = logging.getLogger("app.storage.influxdb")

    def log(err: InfluxDBError) -> str:
        def call() -> None:
            try:
                raise err
            except InfluxDBError as e:
                logger.exception("Error writing to InfluxDB: %s", e)

        return _formatted(JsonFormatter(service="kidde-collector", version="t"), call)

    text = _while_client_open(influx_url, log)
    line = json.loads(text)
    for part in (line["message"], line["exception"]):
        assert "ApiException" in part, part
        assert "400" in part, part
    assert "Traceback" in line["exception"], line["exception"]
    assert "post_write_async" in line["exception"], line["exception"]
    assert PROXY_COOKIE not in text, text
    assert "missing field value" not in text, text


class _Node:
    def __init__(self) -> None:
        self.me = self


class _CarriesNode(RuntimeError):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.node = _Node()


def test_plain_exception_with_a_reference_cycle_is_not_withheld() -> None:
    """The minimal shape: no pydantic, one self-referencing attribute."""
    err = _CarriesNode("disk full on /var/lib/influxdb")
    logger = logging.getLogger("app.storage.influxdb")
    line = json.loads(
        _formatted(
            JsonFormatter(service="kidde-collector", version="t"),
            lambda: logger.error("InfluxDB write failed: %s", err),
        )
    )
    assert line["message"] == "InfluxDB write failed: disk full on /var/lib/influxdb"
