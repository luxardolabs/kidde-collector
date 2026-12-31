"""The dev host's stack: its own InfluxDB and Grafana, no host port, Grafana on the edge.

FLEET-BUILD-DEPLOY-STANDARD, "The dev host": the dev stack runs where the committed DEV_HOST
says and publishes no host port; its Grafana is served by name through the dev host's edge,
which routes by the Grafana's pinned address on `dev-edge`. These read the committed files
compose reads, so a regression fails here, not at the next deploy.
"""

import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
COMPOSE = (REPO / "compose.yml").read_text()
DEV_GRAFANA_ENTRYPOINT = REPO / "ops" / "grafana" / "dev-entrypoint.sh"


def _service(name: str) -> str:
    """One service's block: from its `  <name>:` line to the next top-level key or service."""
    return _service_in(COMPOSE, name)


@pytest.mark.parametrize("name", ["kidde_dev_influxdb", "kidde_dev_grafana"])
def test_the_dev_pair_publishes_no_host_port(name: str) -> None:
    service = _service(name)
    assert "ports:" not in service, name
    assert 'profiles: ["devhost"]' in service, name


def test_the_dev_grafana_is_served_by_name_on_the_edge() -> None:
    """The edge reaches kidde_dev_grafana:3000 on `dev-edge` by its PINNED address: a Grafana
    off that network, or one that joins without its pin (and so takes a random .128+ address),
    cannot be reached."""
    service = _service("kidde_dev_grafana")
    assert "container_name: kidde_dev_grafana" in service
    assert re.search(
        r"^    networks:\n      kidde_front:\n        ipv4_address: 172\.28\.60\.10\n"
        r"(?:      #.*\n)*      dev-edge:\n"
        r"        ipv4_address: 172\.30\.0\.17$",
        service + "\n",
        re.M,
    )
    assert re.search(r"^  dev-edge:\n    external: true$", COMPOSE, re.M)
    toml = (REPO / ".luxarch.toml").read_text()
    # An ops UI is never the stack's front: the collector serves no HTTP.
    assert re.search(r'^\[dev_host\]\nfront = "none"\n', toml + "\n", re.M)
    assert "service =" not in toml.split("[dev_host]", 1)[1].split("\n[", 1)[0]


def test_each_grafana_reaches_its_own_stacks_influxdb() -> None:
    datasource = (
        REPO / "grafana" / "provisioning" / "datasources" / "influxdb.yml"
    ).read_text()
    assert "url: http://${INFLUX_HOST}:8086" in datasource
    assert "INFLUX_HOST: kidde_influxdb\n" in _service("kidde_grafana")
    assert "INFLUX_HOST: 172.28.60.11 " in _service("kidde_dev_grafana")


def test_the_dev_grafana_reads_influxdb_by_address_on_a_network_of_their_own() -> None:
    """Any container on `dev-edge` can claim a name there and receive the InfluxDB token, so the
    dev Grafana uses InfluxDB's pinned address, on a network nothing else joins."""
    influxdb = _service("kidde_dev_influxdb")
    assert "      kidde_front:\n        ipv4_address: 172.28.60.11\n" in influxdb
    assert "dev-edge" not in influxdb
    assert COMPOSE.count("      kidde_front:\n") == 2
    assert (
        "  kidde_front:\n    ipam:\n      config:\n        - subnet: 172.28.60.0/24\n"
        "          ip_range: 172.28.60.128/25\n"
    ) in COMPOSE


def test_every_stack_runs_one_exact_influxdb_and_grafana_version() -> None:
    """The suite and the end-to-end run prove the InfluxDB that ships only when theirs is the
    same image. An exact version keeps a pull from moving a volume to a release whose data an
    older one cannot open."""
    for image, uses in (("influxdb", 3), ("grafana/grafana", 2)):
        tags = re.findall(rf"^    image: {re.escape(image)}:(\S+)$", COMPOSE, re.M)
        assert len(tags) == uses, (image, tags)
        assert len(set(tags)) == 1, (image, tags)
        assert re.fullmatch(r"\d+\.\d+\.\d+", tags[0]), (image, tags)


def _units(panels: list[dict[str, Any]]) -> Iterator[tuple[str, str]]:
    """Each unit a dashboard sets, with the panel or the column (any matcher) it is set on."""
    for panel in panels:
        config = panel.get("fieldConfig", {})
        title = str(panel.get("title", ""))
        if unit := config.get("defaults", {}).get("unit"):
            yield title, unit
        for override in config.get("overrides", []):
            for prop in override["properties"]:
                if prop["id"] == "unit":
                    yield str(override["matcher"].get("options")), prop["value"]
        yield from _units(panel.get("panels", []))


TABLE_GAS_UNITS = {
    ("CO₂ Value", "ppm"),
    ("CO Level", "ppm"),
    ("Peak CO", "ppm"),
    ("TVOC", "conppb"),
}


@pytest.mark.parametrize(
    ("board", "expected"),
    [
        ("by_device", TABLE_GAS_UNITS | {("CO₂", "ppm")}),
        (
            "by_measurement",
            TABLE_GAS_UNITS | {("Peak CO Level", "ppm"), ("TVOC Value", "conppb")},
        ),
    ],
)
def test_the_dashboards_label_each_gas_in_the_unit_kidde_reports(
    board: str, expected: set[tuple[str, str]]
) -> None:
    """CO2 and CO in ppm, TVOC in ppb, by Grafana's own unit ids: it prints an id it does not
    know, such as `conppm`, as the label itself."""
    path = REPO / "grafana" / "shared-local" / f"kidde_collector-{board}.json"
    units = list(_units(json.loads(path.read_text())["panels"]))
    assert expected - set(units) == set()
    names = {name for name, _ in expected}
    assert [u for u in units if u[0] in names and u not in expected] == []
    assert [u for u in units if u[1] == "conppm"] == []
    # A panel and a table column share these names, so each is counted.
    if board == "by_measurement":
        assert units.count(("CO₂ Value", "ppm")) == 2
        assert units.count(("CO Level", "ppm")) == 2


@pytest.mark.parametrize("name", ["kidde_grafana", "kidde_dev_grafana"])
def test_each_grafana_downloads_no_plugin_at_start(name: str) -> None:
    assert '      GF_PLUGINS_PREINSTALL_DISABLED: "true"\n' in _service(name)


def test_the_dev_grafana_starts_through_the_password_guard() -> None:
    service = _service("kidde_dev_grafana")
    # sh exits 0, silently, when its script is a directory, which still mounts where one is
    # already in the file's place. Grafana must then fail loudly, not restart in silence.
    assert 'entrypoint: ["/bin/sh", "-c", "test -f /ops/dev-entrypoint.sh' in service
    assert "exit 1; }; exec /bin/sh /ops/dev-entrypoint.sh" in service
    assert (
        "      - type: bind\n"
        "        source: ./ops/grafana/dev-entrypoint.sh\n"
        "        target: /ops/dev-entrypoint.sh\n"
        "        read_only: true\n"
        "        bind:\n"
        "          create_host_path: false\n"
    ) in service
    # No compose default supplies a password the guard would then have to catch.
    assert "GF_SECURITY_ADMIN_PASSWORD: ${GRAFANA_PASSWORD:-}" in service


def test_a_refused_dev_grafana_fails_the_deploy() -> None:
    """`dev-pin` waits for healthy services; with no healthcheck a Grafana the guard refused
    restarts forever while the deploy reports green."""
    service = _service("kidde_dev_grafana")
    assert re.search(
        r'^    healthcheck:\n      test: \["CMD", "wget", "-q", "-O", "/dev/null", '
        r'"http://localhost:3000/api/health"\]$',
        service,
        re.M,
    )
    assert re.search(r"^      start_period: 120s$", service, re.M)


def test_every_documented_prod_compose_command_names_the_env_file_here() -> None:
    """.env.prod sets ENV_FILE=.env, its name on the prod node; on this machine a compose
    command without ENV_FILE=.env.prod in front finds no such file and fails."""
    for name in (
        "compose.yml",
        "README.md",
        "CLAUDE.md",
        "docs/DEPLOYMENT.md",
        "Makefile",
    ):
        text = re.sub(r"\\\n\s*", " ", (REPO / name).read_text())
        lines = [
            line
            for line in text.splitlines()
            if re.search(r"--env-file[ =]\.env\.(prod|<env>)", line)
            # `docker run` takes the file itself and reads no ENV_FILE.
            and "docker run" not in line
        ]
        assert lines, name
        for line in lines:
            assert "ENV_FILE=.env.prod" in line, f"{name}: {line}"
    makefile = (REPO / "Makefile").read_text()
    assert re.search(
        r"^PROD_DC := ENV_FILE=\.env\.prod \$\(DC\) --env-file \.env\.prod$",
        makefile,
        re.M,
    )


def test_the_documented_deploys_give_the_collector_a_data_dir_it_can_write() -> None:
    """The collector runs as uid 1000: a data directory docker creates is root's, and every
    cycle then fails saving the session cookie."""
    doc = (REPO / "docs" / "DEPLOYMENT.md").read_text()
    (copy_step,) = re.findall(r"^cp \.env\.example \.env\.prod.*$", doc, re.M)
    assert "ENV_FILE=.env " in copy_step
    assert "OUTPUT_VOLUME=./output," in copy_step
    for start in ("docker run -d", "make prod-up "):
        before = doc[: doc.index("\n" + start)].rsplit("```bash", 1)[1]
        assert "chown 1000:1000 output" in before, start
    assert '-v "$PWD/output:/app/output"' in doc
    makefile = (REPO / "Makefile").read_text()
    assert re.search(r"^PROD_DATA_OWNER := 1000:1000$", makefile, re.M)


def test_the_dev_grafanas_address_is_no_other_open_claim() -> None:
    """172.30.0.16 is taken by another repo's dev front; two containers pinned at one
    address on dev-edge make whichever starts second fail, and the edge then serves the
    first under both names."""
    assert "172.30.0.16" not in COMPOSE


def test_a_changed_guard_or_provisioning_recreates_the_dev_grafana() -> None:
    """Compose does not recreate a container when a bind-mounted file changes, so a fix to
    the guard would deploy green while the old container keeps running."""
    makefile = (REPO / "Makefile").read_text()
    assert re.search(r"^DEV_RECREATE := kidde_dev_grafana$", makefile, re.M)
    assert re.search(
        r"^kidde_dev_grafana_RECREATE_PATHS := ops/grafana/dev-entrypoint\.sh"
        r" grafana/provisioning$",
        makefile,
        re.M,
    )


def test_the_stacks_admin_passwords_never_reach_the_collector() -> None:
    """The env file the collector loads also configures its stack's InfluxDB and Grafana."""
    collector = _service("kidde-collector")
    assert re.search(
        r'^    environment:\n      INFLUX_PASSWORD: ""\n      GRAFANA_PASSWORD: ""$',
        collector,
        re.M,
    )


def _guard(
    tmp_path: Path, password: str, cli_exit: int = 0, cli_stdout: str = ""
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the dev Grafana entrypoint with a stand-in `grafana` that records its arguments
    (one call per line) and what it read on stdin (in `<tmp>/stdin`), and prints
    `cli_stdout` on its stdout as the real CLI prints its reasons."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    cli = bin_dir / "grafana"
    cli.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> {calls}\ncat > {tmp_path / "stdin"}\n'
        f"printf '%s' '{cli_stdout}'\nexit {cli_exit}\n"
    )
    cli.chmod(0o755)
    run = subprocess.run(
        ["/bin/sh", str(DEV_GRAFANA_ENTRYPOINT)],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GF_SECURITY_ADMIN_PASSWORD": password,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return run, (calls.read_text().splitlines() if calls.exists() else [])


@pytest.mark.parametrize(
    "password",
    [
        "",
        "admin",
        "ADMIN",
        "choose-a-password",
        "   ",
        # the CLI reads stdin's first line only: `admin\n…` would set `admin`
        "admin\nZq7-unrelated-suffix",
        "S3cret-pw\r",
    ],
)
def test_the_dev_grafana_refuses_a_default_or_published_password(
    tmp_path: Path, password: str
) -> None:
    """Served by name, the dev Grafana never takes a password anyone can guess: none,
    Grafana's default, or the placeholder this public repo's env template shows."""
    run, calls = _guard(tmp_path, password)
    assert run.returncode == 1
    assert "REFUSING" in run.stderr
    assert calls == []


@pytest.mark.parametrize("password", ["S3cret pw with spaces*", "-Rk9vT2qLm8w"])
def test_the_dev_grafana_sets_its_admin_password_on_every_start(
    tmp_path: Path, password: str
) -> None:
    """Grafana applies GF_SECURITY_ADMIN_PASSWORD only when it creates its database, so a
    volume first started with another password keeps it unless the entrypoint sets it each
    start. It goes on stdin, never as an argument: no `ps` shows it, and a leading `-` is no
    flag."""
    run, calls = _guard(tmp_path, password)
    assert calls == [
        "cli --homepath /usr/share/grafana admin reset-admin-password"
        " --password-from-stdin"
    ]
    assert (tmp_path / "stdin").read_text() == password
    assert password not in run.stdout + run.stderr


def test_the_dev_grafana_does_not_start_when_its_password_cannot_be_set(
    tmp_path: Path,
) -> None:
    """The real CLI prints why it refused (a password policy failure) on stdout: that reason
    reaches the container's log beside the REFUSING line."""
    reason = "Error: the new password does not meet the password policy criteria"
    run, calls = _guard(tmp_path, "S3cret-pw", cli_exit=1, cli_stdout=reason)
    assert run.returncode == 1
    assert "REFUSING" in run.stderr
    assert reason in run.stderr
    assert len(calls) == 1


def _service_in(compose: str, name: str) -> str:
    """One service's block in `compose`: from its `  <name>:` line to the next top-level key or
    service."""
    match = re.search(
        rf"^  {re.escape(name)}:(?:[ \t].*)?\n((?:(?:    .*)?\n)+?)(?=^  \S|^\S|\Z)",
        compose,
        re.M,
    )
    assert match, f"compose has no service {name}"
    return match.group(1)


def _unbounded_logging(compose: str) -> list[str]:
    """Every service a deploy can start (all but the test-only profile `make test` runs) that
    does not log through the shared block, read from the file so a new service is judged too."""
    body = compose.split("\nservices:\n", 1)[1]
    # The section ends at the next top-level key; a column-0 comment is still inside it.
    body = re.split(r"^[A-Za-z]", body, maxsplit=1, flags=re.M)[0]
    # Every service is a bare name (an anchor or a trailing comment may follow); a service line
    # in any other form fails here rather than going unread, and no other file adds services.
    assert not re.search(r"^include:|^ +extends:", compose, re.M), (
        "services from another file"
    )
    names = []
    for line in re.findall(r"^  [^ #\n].*$", body, re.M):
        match = re.fullmatch(r"  ([A-Za-z0-9_.-]+):(?:[ \t]+&\S+)?[ \t]*(?:#.*)?", line)
        assert match, f"a service line the logging check cannot read: {line!r}"
        names.append(match.group(1))
    assert "kidde-collector" in names, f"read no services from compose.yml: {names}"
    return [
        name
        for name in names
        if not re.search(
            r'^    profiles: \["test"\][ \t]*(?:#.*)?$',
            _service_in(compose, name),
            re.M,
        )
        and not re.search(r"^    logging: \*logging$", _service_in(compose, name), re.M)
    ]


def test_every_deployed_service_logs_through_the_literal_capped_block() -> None:
    """The driver and its caps are written in compose.yml, never read from an env file the
    repo does not commit: every service a deploy starts logs to json-file, 5 files of 10 MB."""
    assert re.search(
        r'^x-logging: &logging\n  driver: json-file\n  options:\n    max-size: "10m"\n'
        r'    max-file: "5"\n',
        COMPOSE,
        re.M,
    )
    assert _unbounded_logging(COMPOSE) == []


_NEW_SERVICE = '  kidde_backup:\n    profiles: ["devhost"]\n    image: alpine:3\n'


@pytest.mark.parametrize(
    "text",
    [
        _NEW_SERVICE,
        "# ── backups ──\n" + _NEW_SERVICE,
        _NEW_SERVICE.replace("kidde_backup:", "kidde_backup:  # nightly"),
        _NEW_SERVICE.replace("kidde_backup:", "kidde_backup: &backup"),
        _NEW_SERVICE
        + '    # unlike kidde_influxdb_test (profiles: ["test"]) this one is deployed\n',
    ],
    ids=[
        "plain",
        "column-0-comment",
        "name-comment",
        "name-anchor",
        "test-profile-in-comment",
    ],
)
def test_a_new_service_without_the_logging_block_is_caught(text: str) -> None:
    added = COMPOSE.replace("\nnetworks:\n", "\n" + text + "\nnetworks:\n", 1)
    assert added != COMPOSE
    assert _unbounded_logging(added) == ["kidde_backup"]


@pytest.mark.parametrize(
    "text",
    [
        '  "kidde_backup":\n' + _NEW_SERVICE.split("\n", 1)[1],
        "  'kidde_backup':\n" + _NEW_SERVICE.split("\n", 1)[1],
        "  kidde_backup :\n" + _NEW_SERVICE.split("\n", 1)[1],
        "include:\n  - path: ops/backup/compose.yml\n",
    ],
    ids=["double-quoted", "single-quoted", "space-before-colon", "include"],
)
def test_a_service_the_check_cannot_read_fails_it(text: str) -> None:
    added = COMPOSE.replace("\nnetworks:\n", "\n" + text + "\nnetworks:\n", 1)
    assert added != COMPOSE
    with pytest.raises(AssertionError):
        _unbounded_logging(added)


def test_a_column_0_comment_under_services_does_not_end_the_scan() -> None:
    stripped = COMPOSE.replace("    logging: *logging\n", "")
    hidden = stripped.replace("\nservices:\n", "\nservices:\n# the services\n", 1)
    assert "kidde-collector" in _unbounded_logging(hidden)


@pytest.mark.parametrize("influxdb", ["kidde_influxdb", "kidde_dev_influxdb"])
def test_the_collector_starts_after_its_stacks_influxdb_is_healthy(
    influxdb: str,
) -> None:
    """connect() exits when InfluxDB does not answer, so on a cold start the collector waits for
    the bundled InfluxDB; `required: false` keeps a stack without one (prod) from waiting."""
    assert re.search(
        rf"^    depends_on:\n(?:      .*\n)*?      {influxdb}:\n"
        r"        condition: service_healthy\n        required: false\n",
        _service("kidde-collector"),
        re.M,
    ), influxdb
