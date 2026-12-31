"""Fixtures every test gets."""

from pathlib import Path

import pytest

from app.core import config


@pytest.fixture(autouse=True)
def own_output_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The files a collector leaves for its next start belong to one test."""
    monkeypatch.setattr(config, "EXPORT_FOLDER", str(tmp_path))
