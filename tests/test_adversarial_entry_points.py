"""The entry points under attack: whole cycles against odd Kidde and InfluxDB answers.

Each class pairs the attack with a control that takes the same path with a sound input.
"""

import asyncio
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from app.collector.client import KiddeDataset
from app.collector.poller import KiddeCollector
from app.collector.session import KiddeSession
from app.core import config
from app.storage.influxdb import InfluxDBStorage
from tests.test_cycle_resilience import (
    Server,
    device,
    kidde,
    point_endpoints,
    run_cycles,
    storage,
    written_serials,
)
from tests.test_influxdb_live import _query, live

__all__ = ["live", "storage"]

ROOT = Path(__file__).resolve().parent.parent


def dataset(*devices: dict[str, Any]) -> KiddeDataset:
    return KiddeDataset(
        {1: {"id": 1, "label": "Home"}}, {d["id"]: d for d in devices}, None
    )


def heartbeat(tmp_path: Path) -> bool:
    return (tmp_path / config.HEARTBEAT_FILENAME).exists()


async def kidde_with(overrides: dict[tuple[str, str], Any]) -> Server:
    """A Kidde fake of one location and two detectors; `overrides` replaces a route."""
    s = Server()

    async def login(_r: web.Request) -> web.StreamResponse:
        resp = web.json_response({})
        resp.set_cookie("session", "s1")
        return resp

    async def locations(_r: web.Request) -> web.StreamResponse:
        return web.json_response(
            [{"id": 1, "label": "Home"}, {"id": 2, "label": "Cabin"}]
        )

    async def devices(r: web.Request) -> web.StreamResponse:
        lid = int(r.match_info["lid"])
        return web.json_response([device(lid, location_id=lid)])

    async def events(_r: web.Request) -> web.StreamResponse:
        return web.json_response({"events": []})

    routes: dict[tuple[str, str], Any] = {
        ("POST", "/api/v4/auth/login"): login,
        ("GET", "/api/v4/location"): locations,
        ("GET", "/api/v4/location/{lid}/device"): devices,
        ("GET", "/api/v4/location/{lid}/event"): events,
    }
    routes.update(overrides)
    for (method, path), handler in routes.items():
        s.route(method, path, handler)
    return await s.start()


def status(code: int, body: Any = None) -> Any:
    async def handler(_r: web.Request) -> web.StreamResponse:
        return web.json_response({} if body is None else body, status=code)

    return handler


class TestWriteThatNeverReachedInfluxDB:
    """A write that InfluxDB did not acknowledge with 204 must not count as landed."""

    async def _landed(
        self, monkeypatch: pytest.MonkeyPatch, url: str, serial: str
    ) -> bool:
        monkeypatch.setattr(config, "INFLUXDB_URL", url)
        s = InfluxDBStorage()
        await s.connect()
        try:
            return await s.write_dataset(dataset(device(1, serial_number=serial)))
        finally:
            await s.close()

    async def test_control_real_url(self, monkeypatch, live):
        serial = f"ADV{uuid.uuid4().hex}"
        assert await self._landed(monkeypatch, live["url"], serial) is True
        assert _query(live, serial)

    @pytest.mark.parametrize("path", ["/orgs/0123456789abcdef", "/influx", "/signin"])
    async def test_browser_url_on_real_influxdb(self, monkeypatch, live, path):
        serial = f"ADV{uuid.uuid4().hex}"
        try:
            landed = await self._landed(monkeypatch, live["url"] + path, serial)
        except SystemExit:
            landed = False
        assert not _query(live, serial)
        assert landed is False, "reported landed; the real InfluxDB holds no row"

    @pytest.mark.parametrize("code", [302, 200])
    async def test_sso_proxy_login_page(self, monkeypatch, caplog, code):
        proxy = Server()

        async def login_page(_r: web.Request) -> web.StreamResponse:
            return web.Response(text="<html>Sign in</html>", content_type="text/html")

        async def gate(_r: web.Request) -> web.StreamResponse:
            if code == 302:
                raise web.HTTPFound("/login")
            return await login_page(_r)

        proxy.route("GET", "/login", login_page)
        proxy.route("*", "/{tail:.*}", gate)
        await proxy.start()
        for name in ("TOKEN", "ORG", "BUCKET"):
            monkeypatch.setattr(config, f"INFLUXDB_{name}", "x")
        try:
            landed = await self._landed(
                monkeypatch, f"http://127.0.0.1:{proxy.port}", "SNPROXY"
            )
        finally:
            await proxy.stop()
        assert landed is False, "a sign-in page was counted as a landed write"
        assert "did not acknowledge the write" in caplog.text

    async def test_control_proxy_401(self, monkeypatch):
        proxy = Server()
        proxy.route("GET", "/ping", status(204))
        proxy.route("*", "/{tail:.*}", status(401))
        await proxy.start()
        for name in ("TOKEN", "ORG", "BUCKET"):
            monkeypatch.setattr(config, f"INFLUXDB_{name}", "x")
        try:
            landed = await self._landed(
                monkeypatch, f"http://127.0.0.1:{proxy.port}", "SNPROXY"
            )
        finally:
            await proxy.stop()
        assert landed is False


class TestOneOddDeviceCostsOnlyItself:
    @pytest.mark.parametrize(
        "odd",
        [
            pytest.param({}, id="control-sound"),
            pytest.param({"location_id": []}, id="control-unhashable-location"),
            pytest.param(
                {"co2": {"value": 1, "status": {"code": 1}}}, id="status-dict"
            ),
            pytest.param({"co2": {"value": [1], "status": "Good"}}, id="value-list"),
            pytest.param({"life": 10**400}, id="huge-int"),
            pytest.param({"label": "Hall \ud83d"}, id="lone-surrogate-label"),
            pytest.param({"odd\\": 1}, id="key-trailing-backslash"),
            pytest.param({"": 1}, id="empty-key"),
        ],
    )
    async def test_the_alarming_detector_is_still_written(self, live, odd):
        good, bad = f"ADVG{uuid.uuid4().hex}", f"ADVB{uuid.uuid4().hex}"
        s = InfluxDBStorage()
        await s.connect()
        try:
            landed = await s.write_dataset(
                dataset(
                    device(1, serial_number=good, smoke_alarm=True),
                    device(2, serial_number=bad, **odd),
                )
            )
        finally:
            await s.close()
        assert _query(live, good).get("smoke_alarm") is True
        assert landed is (not odd), "a detector went unwritten behind a green check"


class TestOneFailingEndpointCostsOnlyItself:
    @pytest.mark.parametrize("code", [200, 403, 500, 404])
    async def test_events_failure_keeps_the_detectors(
        self, monkeypatch, tmp_path, storage, code
    ):
        """200 is the control."""
        server = await kidde_with(
            {("GET", "/api/v4/location/{lid}/event"): status(code, {"events": []})}
        )
        await run_cycles(monkeypatch, tmp_path, server, storage, 3, get_events=True)
        assert written_serials(storage) == {"SN1", "SN2"}
        assert server.logins() == 1
        assert heartbeat(tmp_path), "events are never stored, so they prove nothing"

    @pytest.mark.parametrize("code", [200, 403, 500])
    async def test_one_location_failure_keeps_the_other_location(
        self, monkeypatch, tmp_path, storage, code
    ):
        async def devices(r: web.Request) -> web.StreamResponse:
            lid = int(r.match_info["lid"])
            if lid == 2 and code != 200:
                return web.json_response({}, status=code)
            return web.json_response([device(lid, location_id=lid)])

        server = await kidde_with({("GET", "/api/v4/location/{lid}/device"): devices})
        await run_cycles(monkeypatch, tmp_path, server, storage, 3)
        assert "SN1" in written_serials(storage)
        assert server.logins() == 1
        assert heartbeat(tmp_path) is (code == 200)

    async def test_a_session_every_location_refuses_logs_in_again(
        self, monkeypatch, tmp_path, storage
    ):
        """The location list can still answer while the session is expired for the devices."""
        (tmp_path / "cookies.json").write_text('{"session": "expired"}')

        async def devices(r: web.Request) -> web.StreamResponse:
            if r.cookies["session"] == "expired":
                return web.json_response({}, status=401)
            lid = int(r.match_info["lid"])
            return web.json_response([device(lid, location_id=lid)])

        server = await kidde_with({("GET", "/api/v4/location/{lid}/device"): devices})
        await run_cycles(monkeypatch, tmp_path, server, storage, 2)
        assert server.logins() == 1
        assert written_serials(storage) == {"SN1", "SN2"}


class TestLoginLoop:
    async def test_control_401_login_backs_off(self, monkeypatch, tmp_path, storage):
        server = await kidde([device(1)], login_status=401)
        await run_cycles(monkeypatch, tmp_path, server, storage, 6)
        assert server.logins() == 1

    @pytest.mark.parametrize("code", [400, 422, 423, 429])
    async def test_a_refused_login_backs_off(
        self, monkeypatch, tmp_path, storage, code
    ):
        server = await kidde([device(1)], login_status=code)
        await run_cycles(monkeypatch, tmp_path, server, storage, 6)
        assert server.logins() == 1

    async def test_a_session_refused_right_after_login_backs_off(
        self, monkeypatch, tmp_path, storage
    ):
        server = await kidde_with({("GET", "/api/v4/location"): status(403)})
        await run_cycles(monkeypatch, tmp_path, server, storage, 6)
        assert server.logins() == 1

    async def test_a_login_without_a_cookie_backs_off(
        self, monkeypatch, tmp_path, storage
    ):
        server = await kidde_with({("POST", "/api/v4/auth/login"): status(200)})
        await run_cycles(monkeypatch, tmp_path, server, storage, 6)
        assert server.logins() == 1
        assert not heartbeat(tmp_path)

    @pytest.mark.parametrize("code", [408, 500, 503])
    async def test_an_outage_at_login_is_retried_every_cycle(
        self, monkeypatch, tmp_path, storage, code
    ):
        """It says nothing about the credentials: a backoff would only lengthen the gap."""
        server = await kidde([device(1)], login_status=code)
        await run_cycles(monkeypatch, tmp_path, server, storage, 3)
        assert server.logins() == 3


class TestDuplicateDevice:
    @pytest.mark.parametrize("second_id", [9, 1], ids=["control-distinct", "duplicate"])
    async def test_a_duplicate_costs_no_other_detector_and_logs_no_record(
        self, monkeypatch, tmp_path, storage, caplog, second_id
    ):
        async def devices(r: web.Request) -> web.StreamResponse:
            lid = int(r.match_info["lid"])
            if lid == 1:
                return web.json_response([device(1), device(5)])
            return web.json_response(
                [device(second_id, location_id=2, address="12 Private Road")]
            )

        server = await kidde_with({("GET", "/api/v4/location/{lid}/device"): devices})
        await run_cycles(monkeypatch, tmp_path, server, storage, 1)
        assert {"SN1", "SN5"} <= written_serials(storage)
        assert "12 Private Road" not in caplog.text
        assert heartbeat(tmp_path) is (second_id == 9)

    async def test_the_same_record_sent_twice_is_no_loss(
        self, monkeypatch, tmp_path, storage
    ):
        server = await kidde([device(1), device(1)])
        await run_cycles(monkeypatch, tmp_path, server, storage, 1)
        assert written_serials(storage) == {"SN1"}
        assert heartbeat(tmp_path)

    @pytest.mark.parametrize("bad_id", [None, "SN-7", float("inf")])
    async def test_a_record_with_no_usable_id_costs_only_itself(
        self, monkeypatch, tmp_path, storage, bad_id
    ):
        server = await kidde([device(1), device(2, id=bad_id)])
        await run_cycles(monkeypatch, tmp_path, server, storage, 1)
        assert written_serials(storage) == {"SN1"}
        assert not heartbeat(tmp_path)


class TestEmptyEnvelope:
    @pytest.mark.parametrize(
        "route", ["/api/v4/location", "/api/v4/location/{lid}/device"]
    )
    @pytest.mark.parametrize(
        "body", [{"error": "maintenance"}, {}], ids=["control", "empty"]
    )
    async def test_a_non_list_answer_is_not_a_healthy_cycle(
        self, monkeypatch, tmp_path, storage, route, body
    ):
        server = await kidde_with({("GET", route): status(200, body)})
        await run_cycles(monkeypatch, tmp_path, server, storage, 1)
        assert written_serials(storage) == set()
        assert not heartbeat(tmp_path), "healthy with no detector written"

    async def test_an_account_with_no_locations_is_healthy(
        self, monkeypatch, tmp_path, storage
    ):
        server = await kidde_with({("GET", "/api/v4/location"): status(200, [])})
        await run_cycles(monkeypatch, tmp_path, server, storage, 1)
        assert heartbeat(tmp_path)


def module_env(tmp_path: Path, **env: str) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "PYTHONDONTWRITEBYTECODE": "1",
        "KIDDE_COLLECTOR_INFLUXDB_TOKEN": "tok",
        "KIDDE_COLLECTOR_INFLUXDB_ORG": "o",
        "KIDDE_COLLECTOR_INFLUXDB_BUCKET": "b",
        "KIDDE_COLLECTOR_KIDDE_USERNAME": "owner@example.com",
        "KIDDE_COLLECTOR_KIDDE_PASSWORD": "pw",
        "KIDDE_COLLECTOR_API_BASE_URL": "http://127.0.0.1:9/api/v4",
        "KIDDE_COLLECTOR_EXPORT_FOLDER": str(tmp_path),
        "KIDDE_COLLECTOR_COOKIES_DIR": str(tmp_path),
        **env,
    }


def run_module(module: str, tmp_path: Path, **env: str) -> tuple[int, str]:
    done = subprocess.run(
        [sys.executable, "-m", module],
        cwd=ROOT,
        env=module_env(tmp_path, **env),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


SECRET = "Zq9secret"
HOST = "127.0.0.1:9"


class TestUrlCredentials:
    """Startup refuses a URL holding credentials, in the JSON log and without printing them."""

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param(f"http://admin:{SECRET}@{HOST}", id="well-formed"),
            pytest.param(f"http://admin:{SECRET}%2Fx@{HOST}", id="encoded"),
            pytest.param(f"admin:{SECRET}@{HOST}", id="no-scheme"),
            pytest.param(f"http://admin:{SECRET}/x@{HOST}", id="slash"),
            pytest.param(f"http://admin:{SECRET}#x@{HOST}", id="hash"),
            pytest.param(f"http://admin:{SECRET}?x@{HOST}", id="question"),
            pytest.param(f"http://admin:{SECRET}\\x@{HOST}", id="backslash"),
            pytest.param(f"http://admin:x@{SECRET}/y@{HOST}", id="at-then-slash"),
            pytest.param(f"http://admin:{SECRET}[x@{HOST}", id="bracket"),
            pytest.param(f"http://admin:{SECRET}\uff1f@{HOST}", id="fullwidth"),
            pytest.param(f"http://{HOST}?u=admin&p={SECRET}", id="query"),
            pytest.param(f"http://{HOST}#token={SECRET}", id="fragment"),
            pytest.param(f"http://admin:{SECRET}", id="host-forgotten"),
            pytest.param(f"http://admin%3A{SECRET}%40{HOST}", id="encoded-at"),
        ],
    )
    @pytest.mark.parametrize("name", ["INFLUXDB_URL", "API_BASE_URL"])
    def test_startup_refuses_the_url_and_never_prints_them(self, tmp_path, name, url):
        env = {"KIDDE_COLLECTOR_INFLUXDB_URL": f"http://{HOST}"}
        env[f"KIDDE_COLLECTOR_{name}"] = url
        code, out = run_module("app.main", tmp_path, **env)
        assert code == 1
        assert [x[:260] for x in out.splitlines() if SECRET.lower() in x.lower()] == []
        assert "Startup aborted: Invalid" in out, out[-300:]

    def test_control_a_plain_url_is_tried(self, tmp_path):
        code, out = run_module(
            "app.main", tmp_path, KIDDE_COLLECTOR_INFLUXDB_URL=f"http://{HOST}"
        )
        assert code == 1
        assert f"could not reach http://{HOST}" in out


class TestHealthAgreesWithTheCollector:
    @pytest.mark.parametrize(
        "interval", ["60", "7200"], ids=["control", "out-of-range"]
    )
    def test_a_two_hour_stale_heartbeat_is_unhealthy(self, tmp_path, interval):
        """The collector falls back to a 60 s poll for an interval past its bound."""
        beat = tmp_path / config.HEARTBEAT_FILENAME
        beat.touch()
        old = time.time() - 7200
        os.utime(beat, (old, old))
        code, out = run_module(
            "app.health.check",
            tmp_path,
            KIDDE_COLLECTOR_FETCH_INTERVAL_SECONDS=interval,
        )
        assert code == 1, out


class TestOutputDir:
    @pytest.mark.parametrize(
        "mode", [0o700, 0o500], ids=["control-writable", "read-only"]
    )
    async def test_an_unwritable_output_dir_is_not_a_login_every_cycle(
        self, monkeypatch, tmp_path, storage, mode
    ):
        out = tmp_path / "out"
        out.mkdir()
        out.chmod(mode)
        server = await kidde([device(1)])
        try:
            await run_cycles(monkeypatch, out, server, storage, 6)
        finally:
            out.chmod(0o700)
        assert server.logins() == 1
        assert written_serials(storage) == {"SN1"}

    async def test_a_refused_cookie_file_that_cannot_be_deleted_is_not_reused(
        self, monkeypatch, tmp_path, storage
    ):
        out = tmp_path / "out"
        out.mkdir()
        (out / "cookies.json").write_text('{"session": "expired"}')

        async def locations(r: web.Request) -> web.StreamResponse:
            if r.cookies["session"] == "expired":
                return web.json_response({}, status=401)
            return web.json_response([{"id": 1, "label": "Home"}])

        server = await kidde_with({("GET", "/api/v4/location"): locations})
        out.chmod(0o500)
        try:
            await run_cycles(monkeypatch, out, server, storage, 4)
        finally:
            out.chmod(0o700)
        assert server.logins() == 1
        assert written_serials(storage) == {"SN1"}

    @pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
    async def test_the_raw_capture_is_owner_only(
        self, monkeypatch, tmp_path, storage, existing
    ):
        """The cookie file in the same directory is the control. Today's file may already
        exist, readable by others."""
        monkeypatch.setattr(config, "WRITE_API_DATA", True)
        if existing:
            for day in (0, 86400):
                name = time.strftime("%Y-%m-%d", time.gmtime(time.time() + day))
                old = tmp_path / f"api_data_{name}.jsonl"
                old.touch()
                old.chmod(0o644)
        await run_cycles(monkeypatch, tmp_path, await kidde([device(1)]), storage, 1)
        modes = {p.name: oct(p.stat().st_mode & 0o777) for p in tmp_path.iterdir()}
        captures = {
            mode for name, mode in modes.items() if name.startswith("api_data_")
        }
        assert modes["cookies.json"] == "0o600"
        assert "0o600" in captures
        assert existing or captures == {"0o600"}

    @pytest.mark.parametrize("blocked", [False, True], ids=["control", "blocked"])
    async def test_a_failed_capture_keeps_the_detectors(
        self, monkeypatch, tmp_path, storage, blocked
    ):
        monkeypatch.setattr(config, "WRITE_API_DATA", True)
        if blocked:
            for day in (0, 86400):
                name = time.strftime("%Y-%m-%d", time.gmtime(time.time() + day))
                (tmp_path / f"api_data_{name}.jsonl").mkdir()
        await run_cycles(monkeypatch, tmp_path, await kidde([device(1)]), storage, 1)
        assert written_serials(storage) == {"SN1"}


class TestShutdown:
    """Docker kills the process 10 seconds after SIGTERM."""

    @pytest.mark.parametrize("delay", [0.2, 30], ids=["control-finishes", "abandoned"])
    async def test_sigterm_during_a_cycle_exits_in_time(self, tmp_path, delay):
        fetching = asyncio.Event()

        async def devices(_r: web.Request) -> web.StreamResponse:
            fetching.set()
            await asyncio.sleep(delay)
            return web.json_response([])

        server = await kidde_with({("GET", "/api/v4/location/{lid}/device"): devices})
        influx = Server()
        influx.route("*", "/{tail:.*}", status(204))
        await influx.start()
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.main",
            cwd=ROOT,
            env=module_env(
                tmp_path,
                KIDDE_COLLECTOR_INFLUXDB_URL=f"http://127.0.0.1:{influx.port}",
                KIDDE_COLLECTOR_API_BASE_URL=f"http://127.0.0.1:{server.port}/api/v4",
                KIDDE_COLLECTOR_REQUEST_TIMEOUT="60",
            ),
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(fetching.wait(), 30)
            process.send_signal(signal.SIGTERM)
            out, _ = await asyncio.wait_for(process.communicate(), 9)
        finally:
            if process.returncode is None:
                process.kill()
            await server.stop()
            await influx.stop()
        assert process.returncode == 0
        assert (b"was abandoned" in out) is (delay == 30)
        assert heartbeat(tmp_path) is (delay != 30)

    async def test_sigterm_during_a_stuck_name_lookup_exits_in_time(self, tmp_path):
        """A lookup runs in a thread nothing can cancel, and exiting would wait for it."""
        script = tmp_path / "stuck_dns.py"
        script.write_text(
            "import runpy, socket, sys, time\n"
            "def stuck(*a, **k):\n"
            "    print('LOOKUP', flush=True)\n"
            "    time.sleep(30)\n"
            "socket.getaddrinfo = stuck\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "runpy.run_module('app.main', run_name='__main__')\n"
        )
        influx = Server()
        influx.route("*", "/{tail:.*}", status(204))
        await influx.start()
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(script),
            cwd=ROOT,
            env=module_env(
                tmp_path,
                KIDDE_COLLECTOR_INFLUXDB_URL=f"http://127.0.0.1:{influx.port}",
                KIDDE_COLLECTOR_API_BASE_URL="http://kidde.invalid/api/v4",
            ),
            stdout=asyncio.subprocess.PIPE,
        )
        assert process.stdout is not None
        try:
            async with asyncio.timeout(30):
                while b"LOOKUP" not in await process.stdout.readline():
                    pass
            process.send_signal(signal.SIGTERM)
            out, _ = await asyncio.wait_for(process.communicate(), 9)
        finally:
            if process.returncode is None:
                process.kill()
            await influx.stop()
        assert process.returncode == 0
        assert b"shutdown complete" in out


class TestBackoffLength:
    @pytest.mark.parametrize("base", [0.5, 1], ids=["control", "equal-to-interval"])
    async def test_the_next_login_comes_when_the_log_says(
        self, monkeypatch, tmp_path, storage, base
    ):
        """Shipped: a 60 s first backoff and a 60 s poll, scaled here to 1 s each."""
        server = await kidde([device(1)], login_status=401)
        point_endpoints(monkeypatch, f"http://127.0.0.1:{server.port}/api/v4")
        monkeypatch.setattr(config, "COOKIES_DIR", tmp_path)
        monkeypatch.setattr(config, "EXPORT_FOLDER", str(tmp_path))
        monkeypatch.setattr(config, "KIDDE_USERNAME", "u")
        monkeypatch.setattr(config, "KIDDE_PASSWORD", "p")
        monkeypatch.setattr(config, "FETCH_INTERVAL_SECONDS", 1)
        monkeypatch.setattr(config, "LOGIN_BACKOFF_BASE_SECONDS", base)
        session = KiddeSession()
        await session.connect()
        stop = asyncio.Event()
        start = time.monotonic()
        loop = asyncio.create_task(KiddeCollector(session, storage).run(stop))
        while server.logins() < 2:
            await asyncio.sleep(0.01)
        gap = time.monotonic() - start
        stop.set()
        await loop
        await session.close()
        await server.stop()
        assert gap < 1.5, f"second login after {gap:.2f} s, logged as 1 s"


class TestLeftoverHeartbeat:
    @pytest.mark.parametrize("leftover", [False, True], ids=["control", "leftover"])
    async def test_an_unwritable_output_dir_goes_on_writing_readings(
        self, monkeypatch, tmp_path, storage, leftover
    ):
        """docs/TROUBLESHOOTING.md: it "goes on writing readings" and is unhealthy."""
        out = tmp_path / "out"
        out.mkdir()
        if leftover:
            (out / config.HEARTBEAT_FILENAME).touch()
        out.chmod(0o500)
        server = await kidde([device(1)])
        try:
            await run_cycles(monkeypatch, out, server, storage, 2)
        finally:
            out.chmod(0o700)
            await server.stop()
        assert written_serials(storage) == {"SN1"}

    @pytest.mark.parametrize("writable", [True, False], ids=["control", "read-only"])
    def test_a_heartbeat_the_collector_cannot_write_proves_nothing(
        self, tmp_path, writable
    ):
        beat = tmp_path / config.HEARTBEAT_FILENAME
        beat.touch()
        beat.chmod(0o644 if writable else 0o444)
        code, out = run_module("app.health.check", tmp_path)
        assert code == (0 if writable else 1), out

    def test_a_heartbeat_that_cannot_be_deleted_is_dated_to_the_epoch(
        self, monkeypatch, tmp_path, storage
    ):
        beat = tmp_path / config.HEARTBEAT_FILENAME
        beat.touch()
        monkeypatch.setattr(config, "EXPORT_FOLDER", str(tmp_path))
        tmp_path.chmod(0o500)
        try:
            KiddeCollector(KiddeSession.__new__(KiddeSession), storage)
        finally:
            tmp_path.chmod(0o700)
        assert beat.stat().st_mtime == 0


# One poll interval, scaled from the shipped 60 s; the first backoff is one interval and
# the cap is sixty, as shipped.
UNIT = 0.05


class TestOutageBesideARefusedLocation:
    @pytest.mark.parametrize("shared", [200, 403], ids=["control", "refused-location"])
    async def test_readings_resume_when_the_outage_ends(
        self, monkeypatch, tmp_path, storage, shared
    ):
        """Location 1 always answers `shared`; location 2 is down for 35 poll intervals."""
        down = False

        async def devices(r: web.Request) -> web.StreamResponse:
            lid = int(r.match_info["lid"])
            if lid == 1:
                return web.json_response([], status=shared)
            if down:
                return web.json_response({}, status=500)
            return web.json_response([device(lid, location_id=lid)])

        server = await kidde_with({("GET", "/api/v4/location/{lid}/device"): devices})
        point_endpoints(monkeypatch, f"http://127.0.0.1:{server.port}/api/v4")
        for name, value in {
            "COOKIES_DIR": tmp_path,
            "EXPORT_FOLDER": str(tmp_path),
            "KIDDE_USERNAME": "u",
            "KIDDE_PASSWORD": "p",
            "FETCH_INTERVAL_SECONDS": UNIT,
            "LOGIN_BACKOFF_BASE_SECONDS": UNIT,
            "LOGIN_BACKOFF_MAX_SECONDS": 60 * UNIT,
        }.items():
            monkeypatch.setattr(config, name, value)
        session = KiddeSession()
        await session.connect()
        stop = asyncio.Event()
        write_api: Any = storage.write_api
        loop = asyncio.create_task(KiddeCollector(session, storage).run(stop))
        try:
            async with asyncio.timeout(20):
                while "SN2" not in written_serials(storage):
                    await asyncio.sleep(UNIT / 5)
                down = True
                await asyncio.sleep(35 * UNIT)
                down = False
                before, ended = write_api.write.await_count, time.monotonic()
                while write_api.write.await_count == before:
                    await asyncio.sleep(UNIT / 5)
                late = (time.monotonic() - ended) / UNIT
        finally:
            stop.set()
            await loop
            await session.close()
            await server.stop()
        assert late < 4, (
            f"first reading {late:.0f} poll intervals after the outage ended, "
            f"{server.logins()} logins"
        )


NAMES = [
    *("plain", "a\\,b", "a\\ b", "a\\=b", " a", "a ", "#x", '"q"', "a\x00b"),
    *("_field", "_measurement", "_time", "\u00e9"),
    *("a,b", "a=b", "\ufffe"),
]
TEXTS = [
    *("plain", "Up\\ Down", "Up\\,Down", "A\\=B", "L\nM", "L\rM", "L\tM", "\x00", " "),
    *("\n", "A\\\n", "\r", "\ufffe", ' "q" ', "a\\\\ b", "\\", "x\\\\"),
]


class TestLineProtocol:
    @pytest.mark.parametrize("where", ["name", "label", "value"])
    async def test_an_odd_record_costs_only_itself(self, live, where):
        """One sound detector beside one odd one, on the real server."""
        s = InfluxDBStorage()
        await s.connect()
        problems: list[str] = []
        try:
            for text in NAMES if where == "name" else TEXTS:
                good, odd = f"G{uuid.uuid4().hex}", f"O{uuid.uuid4().hex}"
                extra: dict[str, Any] = {
                    "name": {text: 1.0},
                    "label": {"label": text},
                    "value": {f"text_{where}": text},
                }[where]
                devices = {
                    1: device(1, serial_number=good),
                    2: device(2, serial_number=odd, **extra),
                }
                landed = await s.write_dataset(
                    KiddeDataset({1: {"label": "H"}}, devices, None)
                )
                got = _query(live, odd)
                if not _query(live, good):
                    problems.append(f"{text[:9]!r}: SOUND LOST landed={landed}")
                if landed and "smoke_alarm" not in got:
                    problems.append(f"{text[:9]!r}: ODD LOST behind landed=True")
                elif landed and where == "name" and got.get(text) != 1.0:
                    problems.append(f"{text[:9]!r}: FIELD LOST behind landed=True")
        finally:
            await s.close()
        assert not problems, "\n" + "\n".join(problems)
