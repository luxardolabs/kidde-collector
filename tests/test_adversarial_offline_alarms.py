"""An offline detector's alarm on a real InfluxDB, and what the status tables read back: each
case beside a control that takes the same path."""

import json
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from app.core import config
from app.storage.influxdb import InfluxDBStorage
from tests.test_adversarial_entry_points import dataset
from tests.test_adversarial_release_audit import lines
from tests.test_cycle_resilience import device, storage
from tests.test_influxdb_live import _query, live

__all__ = ["live", "storage"]

BOARDS = Path(__file__).parents[1] / "grafana" / "shared-local"


def written(storage: InfluxDBStorage) -> dict[str, Any]:
    points = storage.write_api.write.await_args.kwargs["record"]
    return {name: value for p in points for name, value in p._fields.items()}


@pytest.fixture
def measurement(monkeypatch) -> str:
    name = f"kidde_atk_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(config, "MEASUREMENT_DEVICE", name)
    return name


async def status_rows(
    live: dict[str, str], panel_title: str, label: str
) -> list[dict[str, Any]]:
    """The rows the shipped panel's own query gives for a label, read over InfluxQL."""
    board = json.loads((BOARDS / "kidde_collector-by_device.json").read_text())
    (panel,) = [p for p in board["panels"] if p.get("title") == panel_title]
    wanted = {"online", "smoke_alarm", "low_battery_alarm", "end_of_life_alarm"}
    names = [
        s[0]["params"][0]
        for s in panel["targets"][0]["select"]
        if s[0]["params"][0] in wanted
    ]
    columns = ", ".join(f'last("{n}") AS "{n}"' for n in names)
    tags = ", ".join(
        f'"{group["params"][0].removesuffix("::tag")}"'
        for group in panel["targets"][0]["groupBy"]
    )
    query = (
        f'SELECT {columns} FROM "{config.MEASUREMENT_DEVICE}" '
        f"WHERE time > now() - 7d GROUP BY {tags}"
    )
    async with (
        aiohttp.ClientSession() as session,
        session.get(
            f"{live['url']}/query",
            params={"db": live["bucket"], "q": query},
            headers={"Authorization": f"Token {live['token']}"},
        ) as response,
    ):
        answer = await response.json(content_type=None)
    return [
        dict(zip(series["columns"], series["values"][0], strict=True))
        for series in answer["results"][0].get("series", [])
        if series["tags"]["label"] == label
    ]


async def connected() -> InfluxDBStorage:
    s = InfluxDBStorage()
    await s.connect()
    return s


# A metric's number under any other key vanishes behind a landed, silent cycle.
@pytest.mark.parametrize(
    "metric",
    [
        {"value": [922.37], "status": "Good", "Unit": "PPM"},
        {"Value": 922.37, "status": "Good", "Unit": "PPM"},
        {"current": {"value": 922.37}, "status": "Good", "Unit": "PPM"},
    ],
    ids=["control-refused-by-name", "capital-Value", "moved-down-a-level"],
)
async def test_a_reading_under_another_key_is_not_lost_in_silence(
    storage, caplog, metric
):
    landed = await storage.write_dataset(dataset(device(1, co2=metric)))
    assert landed is False
    assert "co2 not stored" in lines(caplog)


# A restart while an alarm is on: its end is never stored.
@pytest.mark.parametrize("restart", [False, True], ids=["control", "restart"])
async def test_an_alarm_that_ended_during_a_restart_ends(live, measurement, restart):
    serial = f"ATK{uuid.uuid4().hex}"
    s = await connected()
    try:
        on = device(1, serial_number=serial, smoke_alarm=True)
        assert await s.write_dataset(dataset(on)) is True
        if restart:
            await s.close()
            s = await connected()
        over = device(1, serial_number=serial, lost=True, smoke_alarm=False)
        for _ in range(3):
            assert await s.write_dataset(dataset(over)) is True
        (row,) = await status_rows(live, "Current Status", "D1")
        assert row["online"] is False
        assert row["smoke_alarm"] is False
    finally:
        await s.close()


# An offline detector's alarm sent as 1 makes InfluxDB refuse its liveness line.
@pytest.mark.parametrize("alarm", [0, True, 1], ids=["control-0", "control-true", "1"])
async def test_an_offline_alarm_sent_as_a_number_keeps_the_liveness_line(
    live, measurement, alarm
):
    serial = f"ATK{uuid.uuid4().hex}"
    s = await connected()
    try:
        first = device(1, serial_number=serial, smoke_alarm=False)
        assert await s.write_dataset(dataset(first)) is True
        lost = device(1, serial_number=serial, lost=True, smoke_alarm=alarm)
        await s.write_dataset(dataset(lost))
        assert _query(live, serial)["online"] is False
    finally:
        await s.close()


# The same for an alarm's end sent as 0: refused, and so sent again, every cycle.
@pytest.mark.parametrize("quiet", [False, 0], ids=["control-false", "0"])
async def test_an_offline_alarms_end_sent_as_a_number_lands(live, measurement, quiet):
    serial = f"ATK{uuid.uuid4().hex}"
    s = await connected()
    try:
        on = device(1, serial_number=serial, smoke_alarm=True)
        assert await s.write_dataset(dataset(on)) is True
        over = device(1, serial_number=serial, lost=True, smoke_alarm=quiet)
        landed = [await s.write_dataset(dataset(over)) for _ in range(4)]
        assert landed == [True] * 4
        fields = _query(live, serial)
        assert (fields["online"], fields["smoke_alarm"]) == (False, False)
    finally:
        await s.close()


# A dead unit and its replacement share a label: the table has one row for both.
@pytest.mark.parametrize("old_first", [True, False], ids=["old-first", "new-first"])
@pytest.mark.parametrize("name", ["end_of_life_alarm", "low_battery_alarm"])
async def test_a_dead_units_alarm_is_not_shown_for_its_replacement(
    live, measurement, name, old_first
):
    s = await connected()
    try:
        old = device(1, label="Kitchen", lost=True, smoke_alarm=False, **{name: True})
        new = device(2, label="Kitchen", smoke_alarm=False, **{name: False})
        pair = (old, new) if old_first else (new, old)
        assert await s.write_dataset(dataset(*pair)) is True
        rows = await status_rows(live, "Safety & Power Status", "Kitchen")
        assert sorted(row[name] for row in rows) == [False, True]
    finally:
        await s.close()


@pytest.mark.parametrize("alarm_last", [True, False], ids=["control", "alarm-first"])
async def test_an_offline_alarm_is_not_hidden_by_a_detector_of_the_same_label(
    live, measurement, alarm_last
):
    s = await connected()
    try:
        ringing = device(1, label="Hallway", lost=True, smoke_alarm=True)
        quiet = device(2, label="Hallway", smoke_alarm=False)
        pair = (quiet, ringing) if alarm_last else (ringing, quiet)
        assert await s.write_dataset(dataset(*pair)) is True
        rows = await status_rows(live, "Current Status", "Hallway")
        assert {row["online"]: row["smoke_alarm"] for row in rows} == {
            False: True,
            True: False,
        }
    finally:
        await s.close()


# An offline alarm sent as a number other than 0 or 1.
@pytest.mark.parametrize("alarm", [1, [1], 2], ids=["control-1", "control-list", "2"])
async def test_an_offline_alarm_with_another_number_is_stored_or_named(
    storage, caplog, alarm
):
    landed = await storage.write_dataset(
        dataset(device(1, lost=True, smoke_alarm=alarm))
    )
    assert "smoke_alarm" in written(storage) or landed is False


# Another detector's lasting refusal repeats this one's end, never undoes it.
async def test_an_end_beside_a_refused_detector_is_stored(live, measurement):
    serial = f"ATK{uuid.uuid4().hex}"
    s = await connected()
    try:
        both = [device(1, serial_number=serial), device(2, temperature=70)]
        assert await s.write_dataset(dataset(*both)) is True
        over = device(1, serial_number=serial, lost=True, smoke_alarm=False)
        bad = device(2, smoke_alarm=5)
        assert await s.write_dataset(dataset(over, bad)) is False
        assert _query(live, serial)["smoke_alarm"] is False
    finally:
        await s.close()
