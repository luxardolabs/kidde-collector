"""The InfluxDB error lines and the startup path against hostile answers, each with a control."""

import asyncio
import json
import logging
import socketserver
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from aiohttp import web
from influxdb_client import InfluxDBClient, Permission, PermissionResource

from app.core import config
from app.storage.influxdb import InfluxDBStorage
from tests.test_adversarial_entry_points import (
    dataset,
    heartbeat,
    kidde_with,
    run_module,
    status,
)
from tests.test_cycle_resilience import device, run_cycles, storage, written_serials
from tests.test_influxdb_live import _query, live

__all__ = ["live", "storage"]

COOKIE = "Zq9cookie"
BODY = "Zq9body"
LABEL = "Zq9label"
SERIAL = "Zq9serial"
PING_OK = (
    b"HTTP/1.1 204 No Content\r\nX-Influxdb-Version: 2.7\r\nConnection: close\r\n\r\n"
)


def answer(status: str, body: bytes, *headers: str) -> bytes:
    head = [
        f"HTTP/1.1 {status}",
        f"Set-Cookie: proxy={COOKIE}",
        "Content-Type: application/json",
        f"Content-Length: {len(body)}",
        "Connection: close",
        *headers,
    ]
    return "\r\n".join(head).encode() + b"\r\n\r\n" + body


@contextmanager
def raw_server(ping: bytes, write: bytes = b"") -> Iterator[str]:
    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            line = self.rfile.readline()
            size = 0
            while (h := self.rfile.readline()) not in (b"\r\n", b""):
                if h.lower().startswith(b"content-length:"):
                    size = int(h.split(b":")[1])
            self.rfile.read(size)
            self.wfile.write(write if b"/api/v2/write" in line else ping)

    class Srv(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    with Srv(("127.0.0.1", 0), Handler) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_address[1]}"
        srv.shutdown()


async def write_to(monkeypatch, url: str, **settings: str) -> bool:
    values = {"URL": url, "TOKEN": "Zq9token", "ORG": "o", "BUCKET": "b", **settings}
    for name, value in values.items():
        monkeypatch.setattr(config, f"INFLUXDB_{name}", value)
    s = InfluxDBStorage()
    await s.connect()
    try:
        return await s.write_dataset(
            dataset(device(1, serial_number=SERIAL, label=LABEL))
        )
    finally:
        await s.close()


@pytest.mark.parametrize("level", ["INFO", "DEBUG"], ids=["control-info", "debug"])
def test_a_refused_ping_logs_no_response_header(tmp_path, level):
    with raw_server(answer("502 Bad Gateway", BODY.encode())) as url:
        code, out = run_module(
            "app.main",
            tmp_path,
            KIDDE_COLLECTOR_INFLUXDB_URL=url,
            KIDDE_COLLECTOR_LOG_LEVEL=level,
        )
    assert code == 1
    assert "answered 502 Bad Gateway" in out
    assert "Unclosed" not in out
    assert "never retrieved" not in out
    assert [x[:400] for x in out.splitlines() if COOKIE in x] == []


@pytest.mark.parametrize("bad", [None, "COOKIES_DIR", "EXPORT_FOLDER"])
def test_an_uncreatable_dir_stops_startup_in_json(tmp_path, bad):
    """None, a server that cannot be reached, is the control."""
    with raw_server(PING_OK) as url:
        env = {"KIDDE_COLLECTOR_INFLUXDB_URL": url if bad else "http://127.0.0.1:9"}
        if bad:
            env[f"KIDDE_COLLECTOR_{bad}"] = "/data/kidde"
        code, out = run_module("app.main", tmp_path, **env)
    assert code == 1
    assert "Unclosed" not in out, out[-1500:]
    assert [x[:200] for x in out.splitlines() if not x.startswith("{")] == []


ODD = {
    "control": (b'{"message":"plain reason"}', "400 Bad Request: plain reason"),
    "null": (b'{"message":null}', "400 Bad Request"),
    "number": (b'{"message":5}', "400 Bad Request"),
    "object": (b'{"message":{"a":"Zq9body"}}', "400 Bad Request"),
    "list": (b'["Zq9body"]', "400 Bad Request"),
    "string": (b'"Zq9body"', "400 Bad Request"),
    "not-utf8": (b"\xff\xfeZq9body", "400 Bad Request"),
    "deep": (b"[" * 200000, "400 Bad Request"),
    "empty-body": (b"", "400 Bad Request"),
}


@pytest.mark.parametrize("case", ODD)
async def test_odd_error_bodies(monkeypatch, caplog, case):
    body, expected = ODD[case]
    with raw_server(PING_OK, answer("400 Bad Request", body)) as url:
        assert await write_to(monkeypatch, url) is False
    lines = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert BODY not in "".join(lines)
    got = lines[-1]
    assert got == f"InfluxDB write failed: {expected}"


async def test_a_missing_reason(monkeypatch, caplog):
    with raw_server(PING_OK, answer("400 ", b'{"message":"m"}')) as url:
        assert await write_to(monkeypatch, url) is False
    assert "InfluxDB write failed: 400: m" in caplog.text


@pytest.mark.parametrize("echo", ["none", "Authorization=Token Zq9token"])
async def test_a_gateway_echoing_the_token(monkeypatch, caplog, echo):
    message = f"Authorization header requires 'Signature' parameter. {echo}"
    body = json.dumps({"message": message}).encode()
    with raw_server(PING_OK, answer("403 Forbidden", body)) as url:
        assert await write_to(monkeypatch, url) is False
    assert "403 Forbidden" in caplog.text
    assert "Zq9token" not in caplog.text


@pytest.mark.parametrize("measurement", ["kidde_adv", ""], ids=["control", "empty"])
async def test_real_influxdb_400(monkeypatch, caplog, live, measurement):
    monkeypatch.setattr(config, "MEASUREMENT_DEVICE", measurement)
    names = {k.upper(): v for k, v in live.items() if k != "url"}
    landed = await write_to(monkeypatch, live["url"], **names)
    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= 20)
    assert landed is bool(measurement)
    assert landed or "missing measurement" in text
    assert LABEL not in text
    assert SERIAL not in text
    assert live["token"] not in text


async def test_real_influxdb_read_only_token(monkeypatch, caplog, live):
    def token() -> str:
        with InfluxDBClient(url=live["url"], token=live["token"], org=live["org"]) as c:
            org = c.organizations_api().find_organizations(org=live["org"])[0]
            res = PermissionResource(type="buckets", org_id=org.id)
            return (
                c.authorizations_api()
                .create_authorization(
                    org_id=org.id,
                    permissions=[Permission(action="read", resource=res)],
                )
                .token
            )

    ro = await asyncio.to_thread(token)
    landed = await write_to(
        monkeypatch, live["url"], TOKEN=ro, ORG=live["org"], BUCKET=live["bucket"]
    )
    assert landed is False
    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= 20)
    assert ro not in text
    assert "permission" in text or "write access" in text, text


@pytest.mark.parametrize(
    "label",
    [
        "Hall",
        "a\\,b",
        "a\\ b",
        "a\\=b",
        "a\\\\ b",
        "a\nb",
        "a\rb",
        "a\x00b",
        'Kid\'s "room"',
        " lead",
        "trail ",
        "#x",
        "\\",
        "a\\\n",
        "a\u2028b",
    ],
    ids=lambda v: ascii(v)[:12].replace("\\", "/"),
)
async def test_an_odd_label_costs_no_other_detector(live, label):
    good, odd = f"ADVG{uuid.uuid4().hex}", f"ADVO{uuid.uuid4().hex}"
    s = InfluxDBStorage()
    await s.connect()
    try:
        landed = await s.write_dataset(
            dataset(
                device(1, serial_number=odd, label=label, smoke_alarm=True),
                device(2, serial_number=good, smoke_alarm=True),
            )
        )
    finally:
        await s.close()
    stored = _query(live, odd)
    assert _query(live, good).get("smoke_alarm") is True
    assert landed is (stored.get("smoke_alarm") is True)


async def test_a_refused_write_logs_no_response_header(monkeypatch, caplog):
    caplog.set_level("INFO")
    with raw_server(PING_OK, answer("502 Bad Gateway", BODY.encode())) as url:
        assert await write_to(monkeypatch, url) is False
    assert "502 Bad Gateway" in caplog.text
    assert COOKIE not in caplog.text
    assert BODY not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "HTTP://admin:Zq9pw@127.0.0.1:9",
        "http:/admin:Zq9pw",
        "http:admin:Zq9pw",
        "http://admin:Zq9pw%2540127.0.0.1:9",
        "http://admin:Zq9pw\uff20127.0.0.1:9",
        "'http://admin:Zq9pw'",
        "http://127.0.0.1:9 Zq9pw",
        "http://[admin:Zq9pw]:9",
        "ftp://Zq9pw/",
        "Zq9pw",
    ],
)
@pytest.mark.parametrize("name", ["INFLUXDB_URL", "API_BASE_URL"])
def test_more_refused_urls_are_not_printed(tmp_path, name, url):
    env = {"KIDDE_COLLECTOR_INFLUXDB_URL": "http://127.0.0.1:9"}
    env[f"KIDDE_COLLECTOR_{name}"] = url
    code, out = run_module("app.main", tmp_path, **env)
    assert code == 1
    assert "Startup aborted: Invalid" in out
    assert "zq9pw" not in out.lower()


@pytest.mark.parametrize(
    ("codes", "logins", "beat"),
    [
        ((200, 200, 200), 0, True),
        ((401, 200, 200), 0, False),
        ((401, 401, 200), 0, False),
        ((401, 500, 200), 0, False),
        ((401, 401, 401), 1, False),
        ((401, 403, 403), 1, False),
        ((500, 500, 500), 0, False),
    ],
)
async def test_mixed_location_answers_over_three_cycles(
    monkeypatch, tmp_path, storage, codes, logins, beat
):
    """From a cached session. All refused: one login, then its backoff."""
    (tmp_path / "cookies.json").write_text('{"session": "cached"}')

    async def devices(r: web.Request) -> web.StreamResponse:
        lid = int(r.match_info["lid"])
        if codes[lid - 1] != 200:
            return web.json_response({}, status=codes[lid - 1])
        return web.json_response([device(lid, location_id=lid)])

    server = await kidde_with(
        {
            ("GET", "/api/v4/location"): status(
                200, [{"id": i, "label": "L"} for i in (1, 2, 3)]
            ),
            ("GET", "/api/v4/location/{lid}/device"): devices,
        }
    )
    await run_cycles(monkeypatch, tmp_path, server, storage, 3)
    assert server.logins() == logins
    assert heartbeat(tmp_path) is beat
    assert written_serials(storage) == {
        f"SN{i}" for i, c in enumerate(codes, 1) if c == 200
    }
