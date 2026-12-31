"""A login answer cut short, an odd record and its neighbours, an offline detector: each case
beside a control that takes the same path."""

import json
import socketserver
import threading
import uuid
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from app.core import config
from app.storage.influxdb import InfluxDBStorage
from tests.test_adversarial_entry_points import dataset, kidde_with
from tests.test_adversarial_release_audit import (
    DEVICES,
    SECRET,
    NoServer,
    lines,
    raw,
    raw_kidde,
)
from tests.test_cycle_resilience import device, run_cycles, storage, written_serials
from tests.test_influxdb_live import _query, live

__all__ = ["live", "storage"]


@pytest.mark.parametrize("cut", [False, True], ids=["control-whole", "cut"])
async def test_a_login_answer_cut_short_logs_no_cookie(
    monkeypatch, tmp_path, storage, caplog, cut
):
    cookie = b"Set-Cookie: s=" + SECRET.encode() + b"; Path=/\r\n"
    if not cut:
        with raw_kidde(cookie) as port:
            await run_cycles(monkeypatch, tmp_path, NoServer(port), storage, 1)
        assert SECRET not in lines(caplog)
        return

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            size = 0
            while (h := self.rfile.readline()) not in (b"\r\n", b""):
                if h.lower().startswith(b"content-length:"):
                    size = int(h.split(b":")[1])
            self.rfile.read(size)
            self.wfile.write(b"HTTP/1.1 200 OK\r\n" + cookie)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        await run_cycles(monkeypatch, tmp_path, NoServer(port), storage, 1)
        srv.shutdown()
    out = lines(caplog)
    assert SECRET not in out, out[:600]


@pytest.mark.parametrize("depth", [1, 45_000], ids=["control", "deep"])
async def test_a_deep_label_costs_no_other_detector(
    monkeypatch, tmp_path, storage, depth
):
    label = b'{"a":' * depth + b"1" + b"}" * depth

    async def devices(r: web.Request) -> web.StreamResponse:
        if r.match_info["lid"] == "2":
            body = b'[{"id":2,"serial_number":"SN2","location_id":2,"label":%b}]'
            return raw(body % label, "application/json")
        return web.json_response([device(1)])

    server = await kidde_with({DEVICES: devices})
    await run_cycles(monkeypatch, tmp_path, server, storage, 1)
    assert "SN1" in written_serials(storage)


async def _store(
    monkeypatch: pytest.MonkeyPatch, live: Any, extra: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    monkeypatch.setattr(
        config, "MEASUREMENT_DEVICE", f"kidde_audit_{uuid.uuid4().hex[:8]}"
    )
    serial = f"AF{uuid.uuid4().hex}"
    s = InfluxDBStorage()
    await s.connect()
    try:
        landed = await s.write_dataset(
            dataset(device(1, **{"serial_number": serial, **extra}))
        )
    finally:
        await s.close()
    return landed, _query(live, serial)


@pytest.mark.parametrize(
    ("extra", "field"),
    [
        pytest.param({"temperature": 150}, "temperature", id="control-temperature"),
        pytest.param({"temperature": {"value": 150}}, "temperature", id="temperature"),
        pytest.param({"life": [3]}, "life", id="life"),
        pytest.param({"batt_volt": {"v": 2.1}}, "batt_volt", id="batt_volt"),
        pytest.param({"last_seen": {"t": 1}}, "last_seen_age_seconds", id="last_seen"),
        pytest.param(
            {"co2": {"value": 5000, "status": "Bad"}}, "co2_value", id="control-co2"
        ),
        pytest.param({"co2": 5000}, "co2_value", id="co2-flat"),
    ],
)
async def test_a_reading_is_stored_under_its_name_or_the_cycle_is_not_landed(
    live, monkeypatch, extra, field
):
    landed, stored = await _store(monkeypatch, live, extra)
    assert field in stored or not landed, stored


@pytest.mark.parametrize("co2", [{}, {"Unit": "PPM"}], ids=["control", "no-value"])
async def test_an_offline_detector_is_landed_whatever_its_frozen_readings(
    live, monkeypatch, co2
):
    """An offline detector's readings are not stored, so one cannot be missing."""
    landed, stored = await _store(monkeypatch, live, {"lost": True, "co2": co2})
    assert stored["online"] is False
    assert landed is True


@pytest.mark.parametrize(
    "name",
    sorted(
        {
            *config.READING_FIELDS,
            *config.WORD_FIELDS,
            "smoke_alarm",
            "co_alarm",
            "gas_alarm",
        }
    ),
)
@pytest.mark.parametrize("value", [[1], {"value": 1}], ids=["list", "object"])
async def test_no_reading_vanishes_behind_a_landed_cycle(storage, caplog, name, value):
    assert await storage.write_dataset(dataset(device(1))) is True
    assert await storage.write_dataset(dataset(device(1, **{name: value}))) is False
    assert f"{name} not stored" in lines(caplog)


@pytest.mark.parametrize("flat", ["Bad", True], ids=["word", "bool"])
async def test_a_metric_sent_as_a_word_is_named_and_not_stored(storage, caplog, flat):
    assert await storage.write_dataset(dataset(device(1, iaq=flat))) is False
    assert "iaq not stored" in lines(caplog)


async def test_a_list_of_capabilities_is_no_reading(storage):
    record = device(1, capabilities=["smoke", "co"], settings={"a": 1}, co2=None)
    assert await storage.write_dataset(dataset(record)) is True


async def test_an_offline_detectors_own_state_is_still_checked(storage, caplog):
    record = device(1, lost=True, battery_state=["low"], co_alarm=[])
    assert await storage.write_dataset(dataset(record)) is False
    assert "Device 1: battery_state not stored" in lines(caplog)


@pytest.mark.parametrize(
    "header",
    [
        pytest.param(b"Set-Cookie: s=" + SECRET.encode() + b"\r\n", id="control"),
        pytest.param(b"Set-Cookie: s: " + SECRET.encode() + b"==\r\n", id="colon"),
    ],
)
async def test_a_cookie_with_an_illegal_name_is_not_logged(
    monkeypatch, tmp_path, storage, caplog, header
):
    """With the level app.main sets for aiohttp's own logger."""
    caplog.set_level("ERROR", "aiohttp.internal")
    with raw_kidde(header) as port:
        await run_cycles(monkeypatch, tmp_path, NoServer(port), storage, 1)
    out = lines(caplog)
    assert SECRET not in out, [x for x in out.splitlines() if SECRET in x]


@pytest.mark.parametrize("depth", [1, 45_000], ids=["control", "deep"])
async def test_two_deep_records_cost_no_other_location(
    monkeypatch, tmp_path, storage, depth
):
    def record(tail: bytes) -> bytes:
        nested = b'{"a":' * depth + tail + b"}" * depth
        return (
            b'{"id":2,"serial_number":"SN2","location_id":2,"label":"x","z":%b}'
            % nested
        )

    async def devices(r: web.Request) -> web.StreamResponse:
        if r.match_info["lid"] == "2":
            return raw(
                b"[" + record(b"1") + b"," + record(b"2") + b"]", "application/json"
            )
        return web.json_response([device(1)])

    server = await kidde_with({DEVICES: devices})
    await run_cycles(monkeypatch, tmp_path, server, storage, 1)
    assert "SN1" in written_serials(storage)


@pytest.mark.parametrize("smoke", [True, "true"], ids=["control", "text"])
async def test_an_alarm_sent_as_text_costs_no_other_field(live, monkeypatch, smoke):
    """InfluxDB refuses a whole line for a word where it holds a yes/no."""
    monkeypatch.setattr(
        config, "MEASUREMENT_DEVICE", f"kidde_r3_{uuid.uuid4().hex[:8]}"
    )
    first, serial = f"R3A{uuid.uuid4().hex}", f"R3B{uuid.uuid4().hex}"
    s = InfluxDBStorage()
    await s.connect()
    try:
        assert await s.write_dataset(dataset(device(1, serial_number=first))) is True
        await s.write_dataset(
            dataset(device(1, serial_number=serial, smoke_alarm=smoke, co_alarm=True))
        )
    finally:
        await s.close()
    assert _query(live, serial).get("co_alarm") is True


def test_the_entrypoint_silences_aiohttps_warnings_about_cookies():
    source = (Path(__file__).parents[1] / "app" / "main.py").read_text()
    assert 'levels={"aiohttp.internal": "ERROR"}' in source


@pytest.mark.parametrize("empty", [[], {}], ids=["list", "object"])
async def test_an_empty_list_of_alarms_is_no_lost_alarm(storage, empty):
    record = device(1, alarm_history=empty, alarms=empty)
    assert await storage.write_dataset(dataset(record)) is True


@pytest.mark.parametrize(
    "media_type", ["Application/JSON; charset=utf-8", "application/vnd.kidde+JSON"]
)
async def test_a_json_media_type_is_read_in_any_case(
    monkeypatch, tmp_path, storage, media_type
):
    async def devices(_r: web.Request) -> web.StreamResponse:
        return raw(json.dumps([device(1)]).encode(), media_type)

    server = await kidde_with({DEVICES: devices})
    await run_cycles(monkeypatch, tmp_path, server, storage, 1)
    assert written_serials(storage) == {"SN1"}


async def test_an_offline_detector_that_keeps_its_readings_is_checked_in_full(
    monkeypatch, storage
):
    monkeypatch.setattr(config, "SKIP_OFFLINE_MEASUREMENTS", False)
    record = device(1, lost=True, co_alarm=[1])
    assert await storage.write_dataset(dataset(record)) is False


@pytest.mark.parametrize(
    "bad",
    [{"last_test_time": [1]}, {"battery_level": 10**400}, {"co2": {"value": [1]}}],
)
async def test_a_lost_time_number_or_metric_is_named(storage, caplog, bad):
    offline = "last_test_time" in bad
    assert await storage.write_dataset(dataset(device(1, lost=offline, **bad))) is False
    assert f"{next(iter(bad))} not stored" in lines(caplog)
