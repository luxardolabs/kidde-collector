"""The memory of active alarms and on an offline detector's alarm point: each case
beside a control that takes the same path."""

import asyncio
import errno
import json
from pathlib import Path
from typing import Any

import pytest

from app.collector.client import MAX_ANSWER_BYTES
from app.collector.poller import KiddeCollector
from app.core import config
from app.storage.influxdb import InfluxDBStorage
from tests.test_adversarial_entry_points import dataset
from tests.test_adversarial_offline_alarms import (
    connected,
    measurement,
    status_rows,
    written,
)
from tests.test_adversarial_release_audit import lines
from tests.test_cycle_resilience import device, storage
from tests.test_influxdb_live import live

__all__ = ["live", "measurement", "storage"]


def reopened(old: InfluxDBStorage) -> InfluxDBStorage:
    """The next process on the same output directory."""
    fresh = InfluxDBStorage()
    fresh.write_api = old.write_api
    fresh._alarms.load()
    return fresh


# One answer within MAX_ANSWER_BYTES, a long label and many alarms: a line each, label and all.
@pytest.mark.parametrize("lost", [False, True], ids=["control-online", "offline"])
async def test_one_answer_does_not_grow_a_hundredfold(storage, lost):
    alarms = {f"alarm{i:05}": True for i in range(40_000)}
    record = device(1, label="L" * 15_900, lost=lost, **alarms)
    answer = len(json.dumps([record], separators=(",", ":")))
    assert answer < MAX_ANSWER_BYTES
    await storage.write_dataset(dataset(record))
    points = storage.write_api.write.await_args.kwargs["record"]
    sent = sum(len(p.to_line_protocol()) for p in points)
    assert sent < 3 * answer


# Alarms of detectors no longer in the account are kept, and rewritten, for ever.
@pytest.mark.parametrize("fresh_ids", [False, True], ids=["control", "new-ids"])
async def test_the_memory_does_not_grow_with_every_cycle(storage, fresh_ids):
    sizes = []
    for cycle in range(10):
        base = 1 + cycle * 1000 * fresh_ids
        records = [device(base + i, smoke_alarm=True) for i in range(1000)]
        await storage.write_dataset(dataset(*records))
        sizes.append(
            (Path(config.EXPORT_FOLDER) / ".active_alarms.json").stat().st_size
        )
    assert max(sizes) < 2 * sizes[0]
    assert len(storage._alarms._names) <= 1000


# A disk that is full for one cycle: the alarm is never written to the file afterwards.
@pytest.mark.parametrize("full", [False, True], ids=["control", "full-for-one-cycle"])
async def test_an_alarm_survives_a_restart_after_a_save_that_failed_once(
    storage, monkeypatch, caplog, full
):
    ringing = dataset(device(1, smoke_alarm=True))
    if full:
        with monkeypatch.context() as patched:

            def no_space(*_: Any, **__: Any) -> int:
                raise OSError(errno.ENOSPC, "No space left on device")

            patched.setattr(Path, "write_text", no_space)
            assert await storage.write_dataset(ringing) is True
        assert "Active alarms not saved" in lines(caplog)
    for _ in range(5):
        assert await storage.write_dataset(ringing) is True
    after = reopened(storage)
    await after.write_dataset(dataset(device(1, lost=True, smoke_alarm=False)))
    assert written(after).get("smoke_alarm") is False


# A stop while InfluxDB's answer is awaited: the alarm is stored there and not remembered.
@pytest.mark.parametrize("slow", [False, True], ids=["control", "stopped-mid-write"])
async def test_an_alarm_stored_by_a_cycle_that_was_stopped_is_remembered(
    storage, monkeypatch, slow
):
    monkeypatch.setattr(config, "SHUTDOWN_GRACE_SECONDS", 0.1)
    stored: list[Any] = []

    async def write(**kwargs: Any) -> bool:
        stored.extend(kwargs["record"])
        if slow and len(stored) == 1:
            await asyncio.sleep(30)
        return True

    storage.write_api.write.side_effect = write

    class Client:
        fresh = False

        async def get_data(self, **_: Any) -> Any:
            return dataset(device(1, smoke_alarm=True))

    class Session:
        async def get_client(self) -> Any:
            return Client()

    stop = asyncio.Event()
    collector = KiddeCollector(Session(), storage)
    asyncio.get_running_loop().call_later(0.2, stop.set)
    await collector.run(stop)
    assert stored[0]._fields["smoke_alarm"] is True
    after = reopened(storage)
    await after.write_dataset(dataset(device(1, lost=True, smoke_alarm=False)))
    assert written(after).get("smoke_alarm") is False


# A metric with no value whose number sits under `status` or `Unit`.
@pytest.mark.parametrize(
    "metric",
    [
        {"Value": 922.37},
        {"value": 1, "status": ["Good"]},
        {"status": 922.37},
        {"status": {"value": 922.37}},
        {"Unit": [922.37]},
    ],
    ids=["control", "control-status-list", "status-number", "status-object", "unit"],
)
async def test_a_number_under_status_or_unit_is_named(storage, caplog, metric):
    landed = await storage.write_dataset(dataset(device(1, co2=metric)))
    assert landed is False
    assert "co2 not stored" in lines(caplog)


# An output directory this process cannot write costs the file, never the alarm.
@pytest.mark.parametrize("mode", [0o700, 0o500], ids=["control", "read-only"])
async def test_an_unwritable_output_directory_costs_no_alarm(storage, tmp_path, mode):
    out = tmp_path
    out.chmod(mode)
    try:
        storage._alarms.load()
        assert await storage.write_dataset(dataset(device(1, smoke_alarm=True))) is True
        over = dataset(device(1, lost=True, smoke_alarm=False))
        assert await storage.write_dataset(over) is True
        assert written(storage)["smoke_alarm"] is False
        assert (out / ".active_alarms.json").exists() is (mode == 0o700)
    finally:
        out.chmod(0o700)


# The panel's own GROUP BY, moved to another location between two cycles.
@pytest.mark.parametrize("location", [1, 2], ids=["control", "moved"])
async def test_a_moved_detector_keeps_one_row(live, measurement, location):
    s = await connected()
    try:
        assert await s.write_dataset(dataset(device(1, smoke_alarm=True))) is True
        over = device(1, lost=True, smoke_alarm=False, location_id=location)
        assert await s.write_dataset(dataset(over)) is True
        rows = await status_rows(live, "Current Status", "D1")
        assert [(r["online"], r["smoke_alarm"]) for r in rows] == [(False, False)]
    finally:
        await s.close()


# The state shown beside the smoke alarm, when both end out of contact.
@pytest.mark.parametrize("name", ["smoke_alarm", "too_much_smoke"])
async def test_a_smoke_state_that_ends_offline_ends(storage, name):
    on = device(1, **{"smoke_alarm": False, name: True})
    await storage.write_dataset(dataset(on))
    await storage.write_dataset(dataset({**on, "lost": True, name: False}))
    assert written(storage).get(name) is False
