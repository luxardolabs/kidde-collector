"""An offline detector's alarm, and an air-quality score Kidde sends without its value."""

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.core import config
from app.storage.active_alarms import MOST_REMEMBERED, ActiveAlarms
from app.storage.influxdb import InfluxDBStorage
from tests.test_adversarial_entry_points import dataset
from tests.test_adversarial_release_audit import lines
from tests.test_cycle_resilience import device, storage
from tests.test_influxdb_live import _query, live

__all__ = ["live", "storage"]

BOARDS = Path(__file__).parents[1] / "grafana" / "shared-local"


def written(storage: InfluxDBStorage) -> dict[str, Any]:
    """The fields of the last cycle's points, together."""
    points = storage.write_api.write.await_args.kwargs["record"]
    return {name: value for p in points for name, value in p._fields.items()}


@pytest.mark.parametrize("name", ["smoke_alarm", "co_alarm", "low_battery_alarm"])
async def test_an_offline_detectors_active_alarm_is_stored(storage, name):
    record = device(1, lost=True, temperature=75, **{name: True})
    assert await storage.write_dataset(dataset(record)) is True
    fields = written(storage)
    assert fields[name] is True
    assert fields["online"] is False
    assert "temperature" not in fields


async def test_an_offline_detectors_quiet_alarm_claims_no_safety(storage):
    record = device(1, lost=True, smoke_alarm=False, co_alarm=None)
    assert await storage.write_dataset(dataset(record)) is True
    assert not {"smoke_alarm", "co_alarm"} & set(written(storage))


@pytest.mark.parametrize("lost", [True, False], ids=["raised-offline", "raised-online"])
async def test_an_alarm_that_ends_while_offline_is_stored_as_ended_once(storage, lost):
    await storage.write_dataset(dataset(device(1, lost=lost, smoke_alarm=True)))
    over = dataset(device(1, lost=True, smoke_alarm=False))
    await storage.write_dataset(over)
    assert written(storage)["smoke_alarm"] is False
    await storage.write_dataset(over)
    assert "smoke_alarm" not in written(storage)


async def test_a_file_that_cannot_be_read_or_written_stops_nothing(
    monkeypatch, tmp_path, storage, caplog
):
    path = tmp_path / "alarms" / ".active_alarms.json"
    alarms = ActiveAlarms(path)
    alarms.add({"1": {"smoke_alarm"}})
    alarms.save()
    assert "Active alarms not saved" in lines(caplog)
    path.parent.mkdir()
    for odd in ("", "[]", '{"1": 5}', "\udcff"):
        path.write_bytes(odd.encode(errors="surrogateescape"))
        fresh = ActiveAlarms(path)
        fresh.load()
        assert fresh.of(1) == frozenset()
    assert "is unreadable and ignored" in lines(caplog)
    alarms.save()
    fresh.load()
    assert fresh.of(1) == {"smoke_alarm"}


def test_a_missing_detector_is_forgotten_only_by_a_complete_answer(tmp_path):
    alarms = ActiveAlarms(tmp_path / "a.json")
    alarms.add({"1": {"smoke_alarm"}, "2": {"co_alarm"}})
    alarms.forget_others({"1"}, complete=False)
    assert alarms.of("2") == {"co_alarm"}
    alarms.forget_others({"1"}, complete=True)
    assert (alarms.of("1"), alarms.of("2")) == ({"smoke_alarm"}, frozenset())
    alarms.add({f"x{i}": {"co_alarm"} for i in range(MOST_REMEMBERED + 1)})
    alarms.forget_others({"1"}, complete=False)
    assert alarms.of("x0") == frozenset()


async def test_an_alarms_end_is_stored_again_until_a_write_lands(storage):
    await storage.write_dataset(dataset(device(1, lost=True, smoke_alarm=True)))
    over = dataset(device(1, lost=True, smoke_alarm=False))
    storage.write_api.write.side_effect = OSError("down")
    assert await storage.write_dataset(over) is False
    storage.write_api.write.side_effect = None
    assert await storage.write_dataset(over) is True
    assert written(storage)["smoke_alarm"] is False


async def test_one_detectors_alarm_ends_no_other_detectors(storage):
    await storage.write_dataset(dataset(device(1, smoke_alarm=True)))
    await storage.write_dataset(dataset(device(2, lost=True, smoke_alarm=False)))
    assert "smoke_alarm" not in written(storage)


async def test_an_offline_detectors_unreadable_alarm_is_named(storage, caplog):
    record = device(1, lost=True, smoke_alarm=[True])
    assert await storage.write_dataset(dataset(record)) is False
    assert "Device 1: smoke_alarm not stored" in lines(caplog)


async def test_the_dashboards_last_value_follows_an_offline_alarm(live, monkeypatch):
    monkeypatch.setattr(
        config, "MEASUREMENT_DEVICE", f"kidde_oa_{uuid.uuid4().hex[:8]}"
    )
    serial = f"OA{uuid.uuid4().hex}"
    s = InfluxDBStorage()
    await s.connect()
    try:
        for smoke in (True, False):
            record = device(1, serial_number=serial, lost=True, smoke_alarm=smoke)
            assert await s.write_dataset(dataset(record)) is True
            assert _query(live, serial)["smoke_alarm"] is smoke
    finally:
        await s.close()


@pytest.mark.parametrize(
    "score", [{"status": "Good", "Unit": ""}, {"status": None}, {"Unit": "ppb"}]
)
async def test_a_score_sent_without_its_value_is_no_error(storage, caplog, score):
    record = device(1, iaq=score, tvoc=score, smoke_alarm=False)
    assert await storage.write_dataset(dataset(record)) is True
    assert "not stored" not in lines(caplog)
    assert written(storage)["smoke_alarm"] is False


@pytest.mark.parametrize(
    ("bad", "shape"),
    [
        ({"value": ["Zq9"], "status": "Zq9"}, "iaq: object (status text, value list)"),
        ({"value": "Zq9"}, "iaq: object (value text)"),
        ({"value": True}, "iaq: object (value yes/no)"),
        ({"value": float("nan")}, "iaq: object (value number)"),
        (["Zq9"], "iaq: list"),
        ("Zq9", "iaq: text"),
    ],
)
async def test_a_refused_value_is_named_by_its_shape_never_its_content(
    storage, caplog, bad, shape
):
    assert await storage.write_dataset(dataset(device(1, iaq=bad))) is False
    out = lines(caplog)
    assert f"iaq not stored, Kidde sent no usable value ({shape})" in out
    assert "Zq9" not in out


async def test_a_refused_objects_shape_is_cut_short(storage, caplog):
    bad = {"value": [], **{f"{i:03}{'k' * 500}": 1 for i in range(500)}}
    assert await storage.write_dataset(dataset(device(1, iaq=bad))) is False
    (record,) = [r for r in caplog.records if "not stored" in r.getMessage()]
    assert len(record.getMessage()) < 1000


@pytest.mark.parametrize("board", ["by_device", "by_measurement"])
@pytest.mark.parametrize(
    ("field", "column"), [("smoke_alarm", "Smoke Alarm"), ("co_alarm", "CO Alarm")]
)
def test_current_status_shows_each_alarm_beside_online(board, field, column):
    text = (BOARDS / f"kidde_collector-{board}.json").read_text()
    (panel,) = [
        p for p in json.loads(text)["panels"] if p.get("title") == "Current Status"
    ]
    selects = [
        [part["params"] for part in select] for select in panel["targets"][0]["select"]
    ]
    assert [[field], [], [column]] in selects
    (organize,) = panel["transformations"]
    index = organize["options"]["indexByName"]
    assert len(set(index.values())) == len(index)
    assert index["Online"] < index[column] < index["Last Seen"]
    (override,) = [
        o
        for o in panel["fieldConfig"]["overrides"]
        if o["matcher"]["options"] == column
    ]
    (mapping,) = [
        p["value"][0]["options"]
        for p in override["properties"]
        if p["id"] == "mappings"
    ]
    assert mapping["true"]["text"] == "ALARM"
    # A detector out of contact keeps its last answer: no green that would read as safe now.
    assert mapping["false"] == {"color": "transparent", "index": 1, "text": "OK"}


@pytest.mark.parametrize("board", ["by_device", "by_measurement"])
def test_an_empty_table_cell_has_no_colour(board):
    """Without a mapping it takes the lowest threshold's: green, for an alarm nobody knows."""
    text = (BOARDS / f"kidde_collector-{board}.json").read_text()
    tables = [p for p in json.loads(text)["panels"] if p["type"] == "table"]
    assert len(tables) == 2
    for table in tables:
        config_ = table["fieldConfig"]
        sets = [config_["defaults"]["mappings"]] + [
            prop["value"]
            for override in config_["overrides"]
            for prop in override["properties"]
            if prop["id"] == "mappings"
        ]
        for mappings in sets:
            assert [
                m["options"]["result"]["color"]
                for m in mappings
                if m["type"] == "special" and m["options"]["match"] == "null"
            ] == ["transparent"]
