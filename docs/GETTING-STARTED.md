# Getting Started

This guide takes you from nothing to device metrics in Grafana. Pick the path that matches what you have.

## Prerequisites

- **Docker** and the **Docker Compose** plugin.
- A **Kidde HomeSafe account** (the email + password you use in the Kidde app) — required for real data, but **not** for the demo.
- For storing and viewing data you need **InfluxDB** (2.x or 3.x) and **Grafana**. You can bring your own, or let the dev/demo stacks run bundled copies for you.

The collector reaches **out** to the Kidde cloud and **out** to InfluxDB. It never listens on an inbound port, so no firewall rules are needed.

## Path 1 — Try it with no account and no hardware (demo)

The demo stack runs a built-in fake Kidde cloud plus a throwaway InfluxDB and Grafana, so you can see the dashboards populate in under a minute.

```bash
make demo-up
# Grafana:  http://localhost:3000  (admin / admin)
make demo-down            # stop (make demo-clean also deletes the data volumes, which make dev-up shares)
```

Grafana is the only service published to the host — InfluxDB stays on the compose network, so it can never collide. If port 3000 is already taken on your machine, override it: `GRAFANA_PORT=13400 make demo-up`.

## Path 2 — Real device data, self-contained (dev)

The dev stack polls your **real** Kidde account and stores it in a **bundled** InfluxDB + auto-provisioned Grafana — everything on your machine, nothing external required.

1. Copy the local override template and add your Kidde credentials:
   ```bash
   cp .env.dev.local.example .env.dev.local
   # edit .env.dev.local — set KIDDE_COLLECTOR_KIDDE_USERNAME / _KIDDE_PASSWORD
   ```
1. Start it:
   ```bash
   make dev-up               # Grafana http://localhost:3000 (admin/admin)
   make dev-logs             # follow the collector
   make dev-down             # stop (make dev-clean also wipes data volumes)
   ```

## Path 3 — Into your existing InfluxDB (collector-only)

If you already run InfluxDB and Grafana, run just the collector and point it at them.

1. Create your environment file from the template:
   ```bash
   cp .env.example .env.dev
   # edit .env.dev — your Kidde creds + your InfluxDB URL / org / bucket / token,
   # REGISTRY= (empty) + TAG=local to run the image you build below, and
   # OUTPUT_VOLUME=kidde_collector_output (a named volume the container can write;
   # a host path must exist and be writable by uid 1000)
   ```
1. Start the collector:
   ```bash
   make build-local                                  # builds kidde-collector:local
   docker compose --env-file .env.dev up -d          # runs it against your InfluxDB
   docker compose --env-file .env.dev logs -f        # follow it
   docker compose --env-file .env.dev down           # stop
   ```

To run the published image directly instead of building locally, see [DEPLOYMENT.md](DEPLOYMENT.md).

## Where to next

- **[DEPLOYMENT.md](DEPLOYMENT.md)** — run the published image, Compose, and remote/production deploys.
- **[CONFIGURATION.md](CONFIGURATION.md)** — every `KIDDE_COLLECTOR_*` variable, defaults, and bounds.
- **[DASHBOARDS.md](DASHBOARDS.md)** — the Grafana dashboards, datasource, and importing them into your own Grafana.
- **[TROUBLESHOOTING.md](TROUBLESHOOTING.md)** — no data, offline devices, re-auth, port clashes, and more.
