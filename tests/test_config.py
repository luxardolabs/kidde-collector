import logging

import pytest

from app.core import config
from app.core.config import ConfigValidator


class TestValidateInt:
    def test_valid(self):
        assert ConfigValidator.validate_int("42") == 42

    def test_bounds_clamp_to_default(self):
        assert ConfigValidator.validate_int("999", max_val=100, default=60) == 60
        assert ConfigValidator.validate_int("1", min_val=10, default=60) == 60

    def test_invalid_falls_back_to_default(self):
        assert ConfigValidator.validate_int("notanint", default=60) == 60

    def test_invalid_without_default_raises(self):
        with pytest.raises(ValueError):
            ConfigValidator.validate_int("notanint")


class TestValidateBool:
    @pytest.mark.parametrize("value", ["true", "1", "yes", "on", "TRUE"])
    def test_truthy(self, value):
        assert ConfigValidator.validate_bool(value) is True

    @pytest.mark.parametrize("value", ["false", "0", "no", "off", "FALSE"])
    def test_falsy(self, value):
        assert ConfigValidator.validate_bool(value) is False

    def test_invalid_falls_back_to_default(self):
        assert ConfigValidator.validate_bool("maybe", default=True) is True

    def test_invalid_without_default_raises(self):
        with pytest.raises(ValueError):
            ConfigValidator.validate_bool("maybe")


class TestValidateLogLevel:
    def test_valid(self):
        assert ConfigValidator.validate_log_level("debug") == "DEBUG"

    def test_invalid_falls_back(self):
        assert ConfigValidator.validate_log_level("chatty") == "INFO"


class TestValidateIntNoDefault:
    def test_out_of_range_without_a_default_raises(self):
        """No default means there is no safe fallback — fail rather than silently clamp."""
        with pytest.raises(ValueError, match="out of range"):
            ConfigValidator.validate_int("9999", min_val=1, max_val=10)


class TestCleartextUrlWarning:
    def test_warns_for_http_to_a_remote_host(self, caplog):
        """http:// to a remote host sends the InfluxDB token in the clear."""
        with caplog.at_level(logging.WARNING, logger="app.core.config"):
            config._warn_if_insecure_url(
                "KIDDE_COLLECTOR_INFLUXDB_URL", "http://influx.example.com:8086"
            )
        assert any("cleartext" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:8086",
            "http://127.0.0.1:8086",
            "http://kidde_influxdb:8086",
            "https://influx.example.com",
            None,
        ],
    )
    def test_no_warning_for_local_or_tls(self, caplog, url):
        """Loopback and compose-internal hosts are not on the wire; https is encrypted."""
        with caplog.at_level(logging.WARNING, logger="app.core.config"):
            config._warn_if_insecure_url("KIDDE_COLLECTOR_INFLUXDB_URL", url)
        assert not [r for r in caplog.records if "cleartext" in r.getMessage()]


class TestDeferredWarnings:
    """Warnings raised while config is imported wait for the fleet handler, then are logged."""

    def test_held_while_no_handler_then_flushed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(config, "_PENDING", [])
        monkeypatch.setattr(config.logger, "hasHandlers", lambda: False)
        config._warn("held %s", 1)
        assert config._PENDING == ["held 1"]
        monkeypatch.undo()
        monkeypatch.setattr(config, "_PENDING", ["held 1"])
        with caplog.at_level(logging.WARNING, logger="app.core.config"):
            config.flush_warnings()
        assert [r.getMessage() for r in caplog.records] == ["held 1"]
        assert config._PENDING == []

    def test_logged_at_once_when_a_handler_exists(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(config, "_PENDING", [])
        with caplog.at_level(logging.WARNING, logger="app.core.config"):
            config._warn("now %s", 2)
        assert [r.getMessage() for r in caplog.records] == ["now 2"]
        assert config._PENDING == []


class TestRedactUrl:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://influx:8086", "http://influx:8086"),
            ("https://influx/influxdb", "https://influx/influxdb"),
            ("http://admin:pw@influx:8086/x", "http://***"),
            ("https://tok@influx", "https://***"),
            ("admin:pw@influx:8086", "***"),
            ("http://admin:p/w@influx:8086", "http://***"),
            ("http://admin:pw", "http://***"),
            ("http://admin%3Apw%40influx:8086", "http://***"),
            ("http://influx:8086?u=admin&p=pw", "http://***"),
            ("http://influx:8086#token=pw", "http://***"),
            (None, None),
            ("", ""),
        ],
    )
    def test_credentials_are_replaced(
        self, url: str | None, expected: str | None
    ) -> None:
        assert config.redact_url(url) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "http://admin:pw@influx.example.com:8086",
            "http://admin:x@pw/y@influx.example.com:8086",
            "http://admin:p[w@influx.example.com:8086",
        ],
    )
    def test_cleartext_warning_is_not_made_from_a_url_with_credentials(
        self, caplog: pytest.LogCaptureFixture, url: str
    ) -> None:
        """Its "host" can be part of the password; startup refuses the URL anyway."""
        with caplog.at_level(logging.WARNING, logger="app.core.config"):
            config._warn_if_insecure_url("X", url)
        assert caplog.records == []


class TestIsHttpUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "http://influx:8086",
            "https://influx.example.com/influxdb/",
            "http://[::1]:8086",
            "HTTP://10.0.0.5",
        ],
    )
    def test_a_plain_address_is_accepted(self, url: str) -> None:
        assert config.is_http_url(url)

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "influx:8086",
            "ftp://influx",
            "http://",
            "http://influx:port",
            "http://influx:0",
            "http://influx:8086 ",
            "http://admin:pw@influx:8086",
            "http://admin:p\\w@influx:8086",
            "http://influx:8086?u=admin&p=pw",
            "http://influx:8086#x",
            '"http://influx:8086"',
            "http://admin%3Apw%40influx:8086",
            "http://[influx",
        ],
    )
    def test_anything_else_is_refused(self, url: str) -> None:
        assert not config.is_http_url(url)
