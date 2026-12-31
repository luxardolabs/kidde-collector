"""The shared alarm line and the memory of active alarms: each case beside a control that takes
the same path."""

import json
import uuid
from pathlib import Path

import pytest

from app.core import config
from app.storage.influxdb import InfluxDBStorage
from tests.test_adversarial_entry_points import dataset
from tests.test_adversarial_offline_alarms import (
    connected,
    measurement,
    status_rows,
)
from tests.test_adversarial_release_audit import lines
from tests.test_cycle_resilience import device, storage
from tests.test_influxdb_live import _query, live

__all__ = ["live", "measurement", "storage"]


# A numeric field named an alarm, which InfluxDB holds as a number, beside a smoke alarm.
@pytest.mark.parametrize("count", [0, 1], ids=["control-0", "1"])
async def test_a_numeric_alarm_field_does_not_cost_the_smoke_alarm(
    live, measurement, count
):
    serial = f"ATK{uuid.uuid4().hex}"
    s = await connected()
    try:
        first = device(1, serial_number=serial, smoke_alarm=False, alarm_count=0)
        assert await s.write_dataset(dataset(first)) is True
        ringing = {**first, "lost": True, "smoke_alarm": True, "alarm_count": count}
        await s.write_dataset(dataset(ringing))
        assert _query(live, serial)["smoke_alarm"] is True
        (row,) = await status_rows(live, "Current Status", "D1")
        assert row["smoke_alarm"] is True
    finally:
        await s.close()


# The same field going from 1 to 0 while the detector is offline.
@pytest.mark.parametrize("before", [0, 1], ids=["control-0", "1"])
async def test_a_numeric_alarm_field_that_ends_offline_lands(live, measurement, before):
    serial = f"ATK{uuid.uuid4().hex}"
    s = await connected()
    try:
        first = device(1, serial_number=serial, smoke_alarm=False, alarm_count=before)
        assert await s.write_dataset(dataset(first)) is True
        lost = {**first, "lost": True, "alarm_count": 0}
        landed = [await s.write_dataset(dataset(lost)) for _ in range(4)]
        ringing = {**lost, "smoke_alarm": True}
        await s.write_dataset(dataset(ringing))
        smoke = _query(live, serial)["smoke_alarm"]
        assert (landed, smoke) == ([True] * 4, True)
    finally:
        await s.close()


# One detector whose alarm names are new on every cycle.
@pytest.mark.parametrize("fresh_names", [False, True], ids=["control", "new-names"])
async def test_one_detectors_alarm_names_do_not_grow_with_every_cycle(
    storage, fresh_names
):
    sizes = []
    for cycle in range(10):
        base = cycle * 10_000 * fresh_names
        alarms = {f"alarm{base + i:07}": True for i in range(10_000)}
        await storage.write_dataset(dataset(device(1, **alarms)))
        saved = Path(config.EXPORT_FOLDER) / ".active_alarms.json"
        sizes.append(saved.stat().st_size)
    assert max(sizes) < 2 * sizes[0], sizes


# A save that goes on failing is one line of log.
@pytest.mark.parametrize("blocked", [False, True], ids=["control", "unwritable"])
async def test_a_save_that_goes_on_failing_is_logged_once(storage, caplog, blocked):
    if blocked:
        (Path(config.EXPORT_FOLDER) / ".active_alarms.json.new").mkdir()
    ringing = dataset(device(1, end_of_life_alarm=True))
    for _ in range(5):
        assert await storage.write_dataset(ringing) is True
    warned = lines(caplog).count("Active alarms not saved")
    assert warned == blocked


# What a stopped process or a hand left in the file's place never stops the start.
@pytest.mark.parametrize(
    "content",
    [
        '{"1": ["smoke_alarm"]}',
        "",
        "[]",
        "null",
        '{"1": 5}',
        '{"1": null}',
        "[" * 200_000,
        "\udcff",
    ],
    ids=["control", "empty", "list", "null", "number", "null-names", "deep", "bytes"],
)
async def test_a_damaged_memory_does_not_stop_the_readings(storage, content):
    path = Path(config.EXPORT_FOLDER) / ".active_alarms.json"
    path.write_bytes(content.encode(errors="surrogateescape"))
    fresh = InfluxDBStorage()
    fresh.write_api = storage.write_api
    fresh._alarms.load()
    ringing = dataset(device(2, smoke_alarm=True))
    assert await fresh.write_dataset(ringing) is True
    assert json.loads(path.read_text()) == {"2": ["smoke_alarm"]}
