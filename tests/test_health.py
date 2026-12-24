import importlib
import os
import time

import pytest

from app.core import config

health = importlib.import_module("app.health.check")


@pytest.fixture
def max_age(monkeypatch):
    """The check's allowed age for the given environment, with both modules re-read."""

    def read(**env):
        for name in ("HEALTH_CHECK_MAX_AGE", "FETCH_INTERVAL_SECONDS"):
            monkeypatch.delenv(f"KIDDE_COLLECTOR_{name}", raising=False)
        for name, value in env.items():
            monkeypatch.setenv(f"KIDDE_COLLECTOR_{name}", value)
        importlib.reload(config)
        return importlib.reload(health).MAX_AGE_SECONDS

    yield read
    monkeypatch.undo()
    importlib.reload(config)
    importlib.reload(health)


class TestMaxAge:
    def test_never_shorter_than_three_poll_intervals(self, max_age):
        """A 15-minute poll must not fail a working collector against the 300s default."""
        assert max_age(HEALTH_CHECK_MAX_AGE="300", FETCH_INTERVAL_SECONDS="900") == 2700

    def test_default_is_the_configured_max_age(self, max_age):
        assert max_age() == 300

    def test_a_valid_max_age_is_used(self, max_age):
        assert max_age(HEALTH_CHECK_MAX_AGE="1200") == 1200

    @pytest.mark.parametrize("value", ["999999", "1", "not-a-number"])
    @pytest.mark.parametrize("name", ["HEALTH_CHECK_MAX_AGE", "FETCH_INTERVAL_SECONDS"])
    def test_an_unusable_setting_falls_back_as_the_collector_does(
        self, max_age, name, value
    ):
        assert max_age(**{name: value}) == 300


class TestHeartbeat:
    """check_heartbeat — healthy only after a cycle that reached InfluxDB, and recently."""

    def _beat(self, tmp_path, age_seconds):
        """Write the heartbeat file with an mtime age_seconds in the past."""
        f = tmp_path / health.HEARTBEAT_FILENAME
        f.touch()
        past = time.time() - age_seconds
        os.utime(f, (past, past))
        return f

    def test_no_successful_cycle_is_unhealthy(self, tmp_path, monkeypatch):
        """The adversarial case: process alive, Kidde login failing, nothing written."""
        monkeypatch.setattr(health, "OUTPUT_DIR", str(tmp_path))
        ok, msg = health.check_heartbeat()
        assert ok is False
        assert "No successful cycle yet" in msg

    def test_missing_output_dir_is_unhealthy(self, tmp_path, monkeypatch):
        monkeypatch.setattr(health, "OUTPUT_DIR", str(tmp_path / "nope"))
        ok, _ = health.check_heartbeat()
        assert ok is False

    def test_fresh_heartbeat_is_healthy(self, tmp_path, monkeypatch):
        self._beat(tmp_path, age_seconds=5)
        monkeypatch.setattr(health, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(health, "MAX_AGE_SECONDS", 300)
        ok, msg = health.check_heartbeat()
        assert ok is True
        assert "Healthy" in msg

    def test_stale_heartbeat_is_unhealthy(self, tmp_path, monkeypatch):
        """Writes stopped succeeding an hour ago: the collector is broken, not healthy."""
        self._beat(tmp_path, age_seconds=3600)
        monkeypatch.setattr(health, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(health, "MAX_AGE_SECONDS", 300)
        ok, msg = health.check_heartbeat()
        assert ok is False
        assert "3600s ago" in msg or "s ago" in msg

    def test_age_is_measured_on_the_absolute_epoch(self, tmp_path, monkeypatch):
        """The age must track real elapsed time, not local wall-clock.

        Guards the tz-aware subtraction: both operands are absolute UTC, so the result is
        the true elapsed time (a naive local subtraction reads 0s across a DST fall-back).
        """
        self._beat(tmp_path, age_seconds=120)
        monkeypatch.setattr(health, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(health, "MAX_AGE_SECONDS", 300)
        ok, msg = health.check_heartbeat()
        assert ok is True
        reported = int(msg.split("cycle ")[1].split("s ago")[0])
        assert 115 <= reported <= 125


class TestHealthcheckCLI:
    """main() is the Docker HEALTHCHECK entrypoint — its exit code IS the container's health.

    Docker reads only the exit code (0 healthy / non-zero unhealthy) and shows stdout in
    `docker inspect .State.Health.Log`. Both halves are the contract, so both are asserted.
    """

    def test_exits_one_before_any_successful_cycle(self, tmp_path, monkeypatch, capsys):
        """Process-alive is not health: with no successful cycle the check must fail."""
        monkeypatch.setattr(health, "OUTPUT_DIR", str(tmp_path))
        with pytest.raises(SystemExit) as exc:
            health.main()
        assert exc.value.code == 1
        assert "UNHEALTHY" in capsys.readouterr().out

    def test_exits_zero_after_a_recent_successful_cycle(
        self, tmp_path, monkeypatch, capsys
    ):
        (tmp_path / health.HEARTBEAT_FILENAME).touch()
        monkeypatch.setattr(health, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(health, "MAX_AGE_SECONDS", 300)
        with pytest.raises(SystemExit) as exc:
            health.main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "HEALTHY" in out and "UNHEALTHY" not in out
        assert "Last successful cycle" in out

    def test_reports_the_build_version_for_the_operator(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(health, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setenv("KIDDE_COLLECTOR_VERSION", "2026.09.0")
        monkeypatch.setenv("KIDDE_COLLECTOR_BUILD_TIMESTAMP", "2026-09-06T00:00:00Z")
        with pytest.raises(SystemExit):
            health.main()
        assert "2026.09.0" in capsys.readouterr().out
