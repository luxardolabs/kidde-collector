"""A login answer cut short, an odd record and its neighbours, an offline detector: each case
beside a control that takes the same path."""

import socketserver
import threading
import uuid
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
    "name", sorted({*config.READING_FIELDS, "smoke_alarm", "co_alarm", "gas_alarm"})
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
