"""One odd answer from Kidde or InfluxDB at a time, each with a control.

It costs what it carries and nothing else, the log says so without quoting it, and the heartbeat
vouches only for a cycle that stored every reading.
"""

import gzip
import json
import socketserver
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from aiohttp import web

from app.collector.client import MAX_ANSWER_BYTES
from app.core import config
from app.core.logging_config import JsonFormatter
from app.storage.influxdb import InfluxDBStorage
from tests.test_adversarial_entry_points import dataset, heartbeat, kidde_with
from tests.test_cycle_resilience import (
    Server,
    device,
    run_cycles,
    storage,
    written_serials,
)
from tests.test_influxdb_live import _query, live

__all__ = ["live", "storage"]

LOGIN = ("POST", "/api/v4/auth/login")
DEVICES = ("GET", "/api/v4/location/{lid}/device")
EVENTS = ("GET", "/api/v4/location/{lid}/event")


def lines(caplog: pytest.LogCaptureFixture) -> str:
    """What the container writes for the captured records."""
    formatter = JsonFormatter("kidde-collector", "0")
    return "\n".join(formatter.format(r) for r in caplog.records)


def login_setting(*cookies: str) -> Any:
    async def login(_r: web.Request) -> web.StreamResponse:
        resp = web.json_response({})
        for cookie in cookies:
            resp.headers.add("Set-Cookie", cookie)
        return resp

    return login


def raw(body: bytes, content_type: str) -> web.Response:
    return web.Response(body=body, headers={"Content-Type": content_type})


class TestCookieTheClientCannotSendBack:
    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param("prefs=en; Path=/", id="control"),
            pytest.param("prefs[lang]=en; Path=/", id="brackets"),
            pytest.param("app:lb=3; Path=/", id="colon"),
            pytest.param("version=4; Path=/", id="reserved-name"),
        ],
    )
    async def test_the_detectors_are_written(
        self, monkeypatch, tmp_path, storage, caplog, extra
    ):
        for _start in range(2):
            server = await kidde_with(
                {LOGIN: login_setting("session=s1; Path=/", extra)}
            )
            await run_cycles(monkeypatch, tmp_path, server, storage, 3)
        errors = {r.getMessage() for r in caplog.records if r.levelname == "ERROR"}
        assert written_serials(storage) == {"SN1", "SN2"}, errors


BODIES = {
    "control": (b"[]", "application/json"),
    "deep-json": (b"[" * 200_000, "application/json"),
    "charset-hex": (b"[]", "application/json; charset=hex"),
}


class TestOneAnswerThatCannotBeDecoded:
    @pytest.mark.parametrize("case", BODIES)
    async def test_one_location_costs_only_itself(
        self, monkeypatch, tmp_path, storage, case
    ):
        async def devices(r: web.Request) -> web.StreamResponse:
            if r.match_info["lid"] == "2":
                return raw(*BODIES[case])
            return web.json_response([device(1)])

        server = await kidde_with({DEVICES: devices})
        await run_cycles(monkeypatch, tmp_path, server, storage, 2)
        assert written_serials(storage) == {"SN1"}

    @pytest.mark.parametrize("case", BODIES)
    async def test_the_events_feed_costs_no_detector(
        self, monkeypatch, tmp_path, storage, case
    ):
        async def events(_r: web.Request) -> web.StreamResponse:
            body, content_type = BODIES[case]
            return raw(body.replace(b"[]", b'{"events":[]}'), content_type)

        server = await kidde_with({EVENTS: events})
        await run_cycles(monkeypatch, tmp_path, server, storage, 2, get_events=True)
        assert written_serials(storage) == {"SN1", "SN2"}


@contextmanager
def raw_kidde(login_headers: bytes) -> Iterator[int]:
    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            size = 0
            while (h := self.rfile.readline()) not in (b"\r\n", b""):
                if h.lower().startswith(b"content-length:"):
                    size = int(h.split(b":")[1])
            self.rfile.read(size)
            self.wfile.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: 2\r\nConnection: close\r\n"
                + login_headers
                + b"\r\n[]"
            )

    class Srv(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    with Srv(("127.0.0.1", 0), Handler) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield srv.server_address[1]
        srv.shutdown()


class NoServer:
    def __init__(self, port: int) -> None:
        self.port = port

    async def stop(self) -> None: ...


SECRET = "Zq9sessionsecret"


@pytest.mark.parametrize(
    "header",
    [
        pytest.param(b"Set-Cookie: s=" + SECRET.encode() + b"\r\n", id="control"),
        pytest.param(b"Set-Cookie: s=" + SECRET.encode() + b"\x00\r\n", id="nul"),
        pytest.param(b"Set-Cookie: s=" + SECRET.encode() + b"\x01\r\n", id="ctl"),
        pytest.param(b"Set-Cookie: s=" + SECRET.encode() + b"\rx\r\n", id="bare-cr"),
        pytest.param(
            b"Set-Cookie: s=" + SECRET.encode() + b"a" * 9000 + b"\r\n", id="long"
        ),
        pytest.param(b"Set-Cookie : s=" + SECRET.encode() + b"\r\n", id="space"),
    ],
)
async def test_a_malformed_login_header_logs_no_cookie(
    monkeypatch, tmp_path, storage, caplog, header
):
    with raw_kidde(header) as port:
        await run_cycles(monkeypatch, tmp_path, NoServer(port), storage, 1)
    out = lines(caplog)
    assert SECRET not in out, [x[:700] for x in out.splitlines() if SECRET in x]


@pytest.mark.parametrize("kind", [int, str], ids=["control-int", "str"])
async def test_a_string_location_id_keeps_the_location_label(
    monkeypatch, tmp_path, storage, kind
):
    async def locations(_r: web.Request) -> web.StreamResponse:
        return web.json_response([{"id": kind(1), "label": "Home"}])

    async def devices(_r: web.Request) -> web.StreamResponse:
        return web.json_response([device(1, id=kind(1), location_id=kind(1))])

    server = await kidde_with(
        {("GET", "/api/v4/location"): locations, DEVICES: devices}
    )
    await run_cycles(monkeypatch, tmp_path, server, storage, 1)
    (call,) = storage.write_api.write.await_args_list
    tags = call.kwargs["record"][0]._tags
    assert tags["location_label"] == "Home" or not heartbeat(tmp_path), tags


class TestReadingLostBehindAGreenCheck:
    @pytest.mark.parametrize(
        ("extra", "field"),
        [
            pytest.param({}, "smoke_alarm", id="control"),
            pytest.param({"smoke_alarm": {"value": True}}, "smoke_alarm", id="object"),
            pytest.param({"smoke_alarm": [True]}, "smoke_alarm", id="list"),
            pytest.param({"lost": "false"}, "smoke_alarm", id="flag-is-text"),
            pytest.param({"co_level": float("inf")}, "co_level", id="infinite"),
            pytest.param({"co2": {"value": 5000}}, "co2_value", id="no-status"),
            pytest.param(
                {"co2": {"value": 5000, "status": "Bad"}}, "co2_value", id="control-co2"
            ),
            pytest.param(
                {"co2": {"value": None, "status": None}}, "smoke_alarm", id="empty-co2"
            ),
        ],
    )
    async def test_the_field_is_stored_or_the_cycle_is_not_landed(
        self, live, monkeypatch, extra, field
    ):
        monkeypatch.setattr(
            config, "MEASUREMENT_DEVICE", f"kidde_audit_{uuid.uuid4().hex[:8]}"
        )
        serial = f"RA{uuid.uuid4().hex}"
        s = InfluxDBStorage()
        await s.connect()
        try:
            landed = await s.write_dataset(
                dataset(device(1, **{"serial_number": serial, **extra}))
            )
        finally:
            await s.close()
        stored = _query(live, serial)
        assert field in stored or not landed, stored


@pytest.mark.parametrize(
    "token", ["Zq9token", "Zq9token\r", "Zq9token\n", "Zq9tokén", "Zq9tok\u2019en"]
)
async def test_an_odd_token_is_not_logged(monkeypatch, live, caplog, token):
    monkeypatch.setattr(config, "INFLUXDB_TOKEN", token)
    s = InfluxDBStorage()
    try:
        await s.connect()
        assert await s.write_dataset(dataset(device(1))) is False
    except SystemExit:
        pass
    finally:
        await s.close()
    out = lines(caplog)
    assert "Zq9tok" not in out, out[:1500]
    assert json.dumps(token)[1:-1] not in out


@pytest.mark.parametrize(
    "odd",
    [
        pytest.param({}, id="control"),
        pytest.param({"label": "L" * 70_000}, id="label-70k"),
        pytest.param({"note": "n" * 3_000_000}, id="string-3mb"),
        pytest.param({"k" * 70_000: 1}, id="key-70k"),
        pytest.param({"time": 5}, id="key-time"),
        pytest.param({"_field": 5, "_measurement": "x"}, id="key-reserved"),
        pytest.param({"a\nb": 5}, id="key-newline"),
        pytest.param({"online": "yes"}, id="key-online-text"),
        pytest.param({"life": 2**63}, id="int-2-63"),
    ],
)
async def test_an_odd_record_costs_no_other_detector(live, monkeypatch, odd):
    monkeypatch.setattr(
        config, "MEASUREMENT_DEVICE", f"kidde_audit_{uuid.uuid4().hex[:8]}"
    )
    good, bad = f"RAG{uuid.uuid4().hex}", f"RAB{uuid.uuid4().hex}"
    s = InfluxDBStorage()
    await s.connect()
    try:
        landed = await s.write_dataset(
            dataset(
                device(1, serial_number=good, smoke_alarm=True),
                device(2, **{"serial_number": bad, "smoke_alarm": True, **odd}),
            )
        )
    finally:
        await s.close()
    assert _query(live, good).get("smoke_alarm") is True
    # A record InfluxDB cannot take, or a field it cannot, leaves the cycle unproven.
    stored = _query(live, bad)
    long_name = any(len(name) == 70_000 for name in odd)
    assert landed is ("smoke_alarm" in stored and not long_name)


@pytest.mark.parametrize(
    ("bad", "lost_with_it"),
    [
        ({"co_level": float("nan")}, {"co_level"}),
        ({"co2": [900]}, {"co2_value", "co2_status"}),
        ({"lost": "true"}, {"lost", "online"}),
        ({"k" * 20_000: 1}, set()),
    ],
    ids=["nan", "list", "flag-is-text", "long-name"],
)
async def test_an_unreadable_field_costs_itself_alone(
    live, monkeypatch, caplog, bad, lost_with_it
):
    """The alarm beside it is stored, the log names it, and the cycle is not landed."""
    monkeypatch.setattr(
        config, "MEASUREMENT_DEVICE", f"kidde_audit_{uuid.uuid4().hex[:8]}"
    )
    serial = f"RAU{uuid.uuid4().hex}"
    s = InfluxDBStorage()
    await s.connect()
    try:
        landed = await s.write_dataset(
            dataset(device(1, **{"serial_number": serial, "smoke_alarm": True, **bad}))
        )
    finally:
        await s.close()
    stored = _query(live, serial)
    assert stored["smoke_alarm"] is True
    assert not lost_with_it & set(stored)
    assert landed is False
    assert next(iter(bad))[:60] in lines(caplog)


async def test_a_flag_that_reads_offline_outweighs_one_that_cannot_be_read(live):
    serial = f"RAF{uuid.uuid4().hex}"
    s = InfluxDBStorage()
    await s.connect()
    try:
        landed = await s.write_dataset(
            dataset(device(1, serial_number=serial, lost=True, offline="no"))
        )
    finally:
        await s.close()
    assert _query(live, serial)["online"] is False
    assert landed is False


async def test_a_saved_cookie_that_cannot_be_sent_is_replaced_by_a_login(
    monkeypatch, tmp_path, storage
):
    (tmp_path / "cookies.json").write_text('{"session": "s", "prefs[lang]": "en"}')
    server = await kidde_with({})
    await run_cycles(monkeypatch, tmp_path, server, storage, 1)
    assert server.logins() == 1
    assert written_serials(storage) == {"SN1", "SN2"}


@pytest.mark.parametrize(
    ("body", "headers", "says"),
    [
        (b" " * (MAX_ANSWER_BYTES + 1), {}, "over 16777216 bytes"),
        (
            gzip.compress(b" " * (4 * MAX_ANSWER_BYTES)),
            {"Content-Encoding": "gzip"},
            "over 16777216 bytes",
        ),
        (b"Zq9secret", {"Content-Type": "text/html"}, "text/html, not JSON"),
        (b"Zq9secret", {}, "not readable JSON"),
    ],
    ids=["large", "compressed", "page", "not-json"],
)
async def test_an_answer_that_cannot_be_read_is_named_and_not_quoted(
    monkeypatch, tmp_path, storage, caplog, body, headers, says
):
    async def locations(_r: web.Request) -> web.StreamResponse:
        return web.Response(
            body=body, headers={"Content-Type": "application/json", **headers}
        )

    server = await kidde_with({("GET", "/api/v4/location"): locations})
    await run_cycles(monkeypatch, tmp_path, server, storage, 1)
    out = lines(caplog)
    assert says in out
    assert "Zq9secret" not in out
    assert not heartbeat(tmp_path)


@pytest.mark.parametrize("code", [0, 301, 307], ids=["control", "301", "307"])
async def test_a_redirecting_influxdb(monkeypatch, live, caplog, code):
    """A write is landed only when it is stored, and only the InfluxDB host gets the token."""
    real, serial = live["url"], f"RAR{uuid.uuid4().hex}"
    front = Server()

    async def redirect(r: web.Request) -> web.StreamResponse:
        return web.Response(status=code, headers={"Location": real + r.path_qs})

    front.route("*", "/{tail:.*}", redirect)
    await front.start()
    if code:
        monkeypatch.setattr(config, "INFLUXDB_URL", f"http://127.0.0.1:{front.port}")
    s = InfluxDBStorage()
    await s.connect()
    try:
        landed = await s.write_dataset(dataset(device(1, serial_number=serial)))
    finally:
        await s.close()
        await front.stop()
    assert landed is bool(_query(live, serial))
    assert landed is (code == 0)
