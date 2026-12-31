# Deployment

How to deploy the collector — from a single `docker run` to a remote production node. For local development stacks (demo/dev), see [GETTING-STARTED.md](GETTING-STARTED.md).

## The image

Published multi-arch (linux/amd64 + linux/arm64) to the GitHub Container Registry:

```
ghcr.io/luxardolabs/kidde-collector:<version>    # pinned (immutable per version)
ghcr.io/luxardolabs/kidde-collector:latest       # moves to each new release
```

Pin a specific `:<version>` for anything you run unattended: a version tag never changes, so a restart runs the same bits and you can roll back. `:latest` follows the newest release and is there for trying the collector out. The image runs as a non-root user (`appuser`, uid 1000) and has no build tooling in it.

## The run stacks (one compose.yml, five profiles)

| Stack          | how it runs                                                                | source          | InfluxDB/Grafana          | make                                       |
| -------------- | -------------------------------------------------------------------------- | --------------- | ------------------------- | ------------------------------------------ |
| collector-only | `--env-file .env.dev` (no profile)                                         | real            | external (yours)          | `docker compose --env-file .env.dev up -d` |
| prod           | `ENV_FILE=.env.prod … --env-file .env.prod` (no profile)                   | real            | external (yours)          | `make prod-*`                              |
| dev            | `KIDDE_LOCAL_ENV_FILE=.env.dev.local … --env-file .env.demo --profile dev` | real            | bundled, auto-provisioned | `make dev-up`                              |
| demo           | `--env-file .env.demo --profile demo`                                      | fake (emulator) | bundled, auto-provisioned | `make demo-up`                             |
| test           | `--env-file .env.e2e --profile e2e`                                        | fake            | bundled, no Grafana       | `make test-e2e`                            |

All stacks are `.yml`, run on the Docker bridge network (the Kidde API is a cloud endpoint — no host networking), and Compose never builds except the fake-Kidde harness in the demo/test stacks.

## Configuration and secrets

All configuration is via `KIDDE_COLLECTOR_*` environment variables ([CONFIGURATION.md](CONFIGURATION.md) has the full list). Secrets live in **gitignored** env files — only `.env.example` (the template) is committed.

```bash
cp .env.example .env.prod      # then set ENV_FILE=.env and OUTPUT_VOLUME=./output, and fill in Kidde creds + your InfluxDB URL/org/bucket/token
```

Required: `KIDDE_COLLECTOR_KIDDE_USERNAME`, `_KIDDE_PASSWORD`, `_INFLUXDB_URL`, `_INFLUXDB_TOKEN`, `_INFLUXDB_ORG`, `_INFLUXDB_BUCKET`. Inside a Compose network, set `_INFLUXDB_URL` to the InfluxDB **service name** (e.g. `http://influxdb:8086`), not `localhost`.

## Option A — `docker run`

Simplest single-container deploy against an InfluxDB you already run. The collector runs as uid 1000 and must own its data directory, or it can save neither its session cookie nor its health heartbeat, and the container reports unhealthy:

```bash
mkdir -p output && sudo chown 1000:1000 output
docker run -d --name kidde-collector --restart always \
  --env-file .env.prod \
  -v "$PWD/output:/app/output" \
  ghcr.io/luxardolabs/kidde-collector:<version>
```

`<version>` is the newest one on the [releases page](https://github.com/luxardolabs/kidde-collector/releases).

The `output/` volume holds the persisted session cookie (so restarts don't re-login), the alarms that are active (so their end is stored after a restart) and, if enabled, raw API captures. The image ships a `HEALTHCHECK` (`python -m app.health.check`).

## Option B — Docker Compose (collector-only)

The no-profile stack of `compose.yml` runs the published image against your external InfluxDB. `.env.prod` pins the exact `TAG` — a deployable never rolls, so there is no `:latest` here:

```bash
mkdir -p output && sudo chown 1000:1000 output   # the data dir, owned by the collector's uid
make prod-up                   # ENV_FILE=.env.prod docker compose --env-file .env.prod pull, then up -d
docker logs -f kidde-collector # follow
docker ps --filter name=kidde-collector   # status and health
make prod-down                 # stop
```

## Option C — Remote production node (over SSH)

Build on your build host, push the image, then deploy to a node that only pulls images (no source, no builds). Set the target once with `PROD_NODE`:

```bash
# on the build host — cut a release (private registry) then promote to GHCR.
# `release` refuses a dirty tree, an already-released VERSION, or a VERSION not tagged at HEAD,
# and scans every platform of the candidate before any release tag points at it.
git tag -a v$(cat VERSION) -m v$(cat VERSION) && git push origin v$(cat VERSION)
make release && make release-public

# deploy the released VERSION to the node
make prod-deploy  PROD_NODE=collector01.example.com
```

`make prod-deploy` runs from a clean checkout of the release. It refuses a version that is not published, pins `TAG` in `.env.prod`, sends `compose.yml` and the env file to the node (checksummed), pulls, creates a missing data directory under the deploy dir owned by uid 1000, recreates the container, and passes only when the `kidde-collector` container runs that release and its own health check is healthy. It pulls `ghcr.io/luxardolabs/kidde-collector`, so `.env.prod` has `REGISTRY=ghcr.io`; for another registry, set `PROD_IMAGE` to match.

The node holds the env file as `.env`, so `.env.prod` must set `ENV_FILE=.env`. It must also set `OUTPUT_VOLUME=./output`: the deploy creates a missing data directory only under the deploy dir, so any other host path has to exist on the node already, owned by uid 1000.

Operating the node:

```bash
make prod-sync    PROD_NODE=…   # send compose.yml + the env file only; restarts nothing
make prod-ps      PROD_NODE=…   # container status
make prod-logs    PROD_NODE=…   # follow logs
make prod-health  PROD_NODE=…   # fail unless the container is running, healthy and staying up
```

To roll back, set `TAG=<older>` in `.env.prod`, send it, and recreate on the node. This works back to the first 2026 release. (`make prod-deploy` always deploys the checkout's own `VERSION` and rewrites `TAG`.)

```bash
make prod-sync    PROD_NODE=…
ssh root@… 'cd /opt/kidde-collector && docker compose pull && docker compose up -d --wait'
make prod-health  PROD_NODE=…
```

Releases before 2026.10.3 have a health check that proves only that the process runs, so after rolling back that far, confirm in `make prod-logs` that writes succeed.

The deploy dir on the node (`/opt/kidde-collector`, or `PROD_DIR`) holds only `compose.yml`, `.env`, and the `output/` bind mount — never source. Delete a `.env.prod` found there: nothing reads it, and it holds credentials.

## Health, restart, and data

- **Health:** `docker exec kidde-collector python -m app.health.check`, in the running container — non-zero exit means unhealthy. Healthy means a cycle reached InfluxDB recently: the collector touches `output/.last_success` after each successful write and clears it at startup. A collector that cannot log in to Kidde or write to InfluxDB goes unhealthy instead of reporting alive. See `KIDDE_COLLECTOR_HEALTH_CHECK_MAX_AGE`.
- **Restart:** every long-running service uses `restart: unless-stopped`, written in `compose.yml` itself (no env variable sets it). A collector stopped by hand stays down across a daemon or host restart until it is started again.
- **Logs:** every deployed service logs through `compose.yml`'s shared `x-logging` block, written literally: the `json-file` driver, at most 5 files of 10 MB per container, so a stream of errors cannot fill the node's disk. The block names its driver, so a Docker daemon whose default driver is another one (Loki, journald) does not receive these containers' logs; read them with `docker logs`, or `make prod-logs` for a remote node.
- **State:** the only durable state is `output/` (the session cookie, the active alarms and optional captures). InfluxDB holds the metrics.

## Upgrading

On a remote node, check out the new release's tag and run `make prod-deploy PROD_NODE=…`, which pins `TAG` for you. With `make prod-up`, set the new `TAG` in `.env.prod` first. Released `:<version>` tags are immutable, so a pinned deploy never changes under you.
