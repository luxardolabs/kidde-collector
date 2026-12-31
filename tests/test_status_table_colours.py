"""What the status tables show for a detector out of contact."""

import json
from pathlib import Path
from typing import Any

import pytest

from tests.test_adversarial_entry_points import dataset
from tests.test_adversarial_offline_alarms import (
    connected,
    measurement,
    status_rows,
)
from tests.test_cycle_resilience import device
from tests.test_influxdb_live import live

__all__ = ["live", "measurement"]

BOARDS = Path(__file__).parents[1] / "grafana" / "shared-local"
GREEN = "#4caf50"


def shown(panel_title: str, column: str, value: Any) -> dict[str, Any]:
    """What the shipped panel's own mapping makes of a value: its text and its colour."""
    board = json.loads((BOARDS / "kidde_collector-by_device.json").read_text())
    (panel,) = [p for p in board["panels"] if p.get("title") == panel_title]
    (override,) = [
        o
        for o in panel["fieldConfig"]["overrides"]
        if o["matcher"]["options"] == column
    ]
    (mappings,) = [p["value"] for p in override["properties"] if p["id"] == "mappings"]
    key = {True: "true", False: "false"}[value]
    return mappings[0]["options"][key]


# Read with each table's own query and colours.
@pytest.mark.parametrize("panel", ["Current Status", "Safety & Power Status"])
@pytest.mark.parametrize("was_ringing", [False, True], ids=["quiet", "ended-offline"])
async def test_a_detector_out_of_contact_is_not_green(
    live, measurement, panel, was_ringing
):
    s = await connected()
    try:
        first = device(1, smoke_alarm=was_ringing, offline=False)
        assert await s.write_dataset(dataset(first)) is True
        gone = device(1, smoke_alarm=False, offline=True)
        assert await s.write_dataset(dataset(gone)) is True
        (row,) = await status_rows(live, panel, "D1")
        assert row["smoke_alarm"] is False
        assert row["online"] is False
        assert shown(panel, "Online", False)["text"] == "Offline"
        assert shown(panel, "Smoke Alarm", row["smoke_alarm"])["color"] != GREEN
    finally:
        await s.close()
