# Troubleshooting

Common issues and how to resolve them. Start by reading the collector logs — most problems are visible there:

```bash
docker compose --env-file .env.dev logs -f   # collector-only stack
make dev-logs    # dev stack
make demo-logs   # demo stack
# or: docker logs -f kidde-collector
```

## Dashboards show "No data"

Work through these in order:

1. **Is the collector writing?** The logs print a line each cycle (`Processing cycle completed in …`). If it errors on login or InfluxDB, fix that first.
1. **DBRP mapping (InfluxDB 2.x).** The dashboards use InfluxQL, which on InfluxDB 2.x needs a DBRP mapping. The bundled stacks create it automatically; for your own InfluxDB see [DASHBOARDS.md](DASHBOARDS.md#influxdb-2x--influxql-the-dbrp-mapping).
1. **Datasource.** Make sure the dashboard's `${data_source}` variable points at the right InfluxDB, and that the datasource's database name matches your bucket.
1. **Bucket/org/token.** A 401/404 from InfluxDB (visible in the logs) means the token, org, or bucket is wrong.
1. **InfluxDB URL.** `InfluxDB did not acknowledge the write` means `KIDDE_COLLECTOR_INFLUXDB_URL` reaches a web page, not the API: use the server's address (`http://host:8086`), not a page of its web UI or a sign-in proxy. Nothing is stored and the container reports unhealthy.

## Collector can't log in to Kidde

- Double-check `KIDDE_COLLECTOR_KIDDE_USERNAME` / `_KIDDE_PASSWORD` — they're the same credentials as the Kidde HomeSafe app.
- If you changed your Kidde password, update the env file and restart.
- A rejected login logs `Kidde rejected the login (N in a row)` with Kidde's status and the collector **backs off** before trying again: 60 seconds, doubling per rejection up to an hour, so a wrong password cannot get the account throttled or locked. Any 4xx but a 408 counts as a rejection (a 423 or 429 means Kidde has locked or throttled the account), and so does a login whose session Kidde refuses straight away. A restart retries straight away. An outage (a 5xx or no answer) is retried every cycle.
- The collector logs in once and caches the session cookie in `output/`; a `401` or `403` clears it and forces a clean re-login on the next cycle. An occasional re-login is normal, not an error.
- An unreadable cookie file (truncated by a crash or a full disk) is logged as `Cookie cache … is unusable`, deleted, and replaced by a fresh login in the same cycle. There is nothing to clean up by hand.
- `Session cookie not saved` means the collector cannot write `output/`. It keeps the session in memory and goes on writing readings, but the container reports unhealthy, because the health heartbeat lives in the same directory. Give the directory to uid 1000.

## A device shows offline / stopped reporting measurements

Kidde keeps unresponsive devices in the account and returns their **frozen last-known readings** with `lost` / `offline` / `contact_lost` set. By default (`KIDDE_COLLECTOR_SKIP_OFFLINE_MEASUREMENTS=true`) the collector writes **only a liveness point** for those — `online=false` plus identity/status fields — and no environmental measurements, so the trends gap out instead of drawing misleading flat lines. The one exception is an alarm Kidde still reports as active, which is stored and shown (see [Offline devices](CONFIGURATION.md#offline-devices)).

- To bring a device back: reset it in the Kidde app (offline detectors usually need a physical reset).
- To record the frozen readings anyway, set `KIDDE_COLLECTOR_SKIP_OFFLINE_MEASUREMENTS=false`.

## A device draws a flat/static line

That's an offline device with `SKIP_OFFLINE_MEASUREMENTS=false` — Kidde is returning the same frozen reading every cycle. Set it back to `true` (the default) to gap out offline devices instead.

## Grafana’s port (3000) is already in use

Grafana is the **only** service published to the host — InfluxDB stays on the compose network, so it cannot collide. The default is Grafana's own `3000`. If something else on your machine already holds it:

```bash
GRAFANA_PORT=13400 make demo-up
```

## Upgrading the bundled InfluxDB and Grafana

The bundled stacks run InfluxDB 2.10 and Grafana 13. When InfluxDB 2.10 first starts on data written by InfluxDB 2.7, it migrates that data and stores your API tokens as hashes. Your token and history keep working, but InfluxDB 2.7 can't start on the migrated data. Copy the volumes first, so you can go back.

**If you edited one of the two bundled dashboards in Grafana,** the new version replaces your edit. Before you start, open it and use *Save as* to keep your version under another name. Dashboards you made yourself are not touched.

This is for a stack started with `make dev-up`. If you have only ever run the demo, and saved nothing in its Grafana, you can start fresh instead: `make demo-clean && make demo-up`. That deletes every reading and every dashboard you made or saved, and the demo shares its volumes with `make dev-up`, so it deletes your real history too if you have ever run that here. When in doubt, follow the steps below. If the demo is what you run, use `make demo-down` and `make demo-up` in them instead of `make dev-down` and `make dev-up`. A collector that writes to your own InfluxDB is not affected.

1. Stop the stack with the checkout you have now. The data stays in its volumes:

   ```bash
   make dev-down
   ```

1. Copy the three volumes into one backup volume. It must end with `backup complete`:

   ```bash
   docker run --rm \
     -v kidde-collector_kidde_influxdb_data:/from/influxdb_data:ro \
     -v kidde-collector_kidde_influxdb_config:/from/influxdb_config:ro \
     -v kidde-collector_kidde_grafana_data:/from/grafana_data:ro \
     -v kidde-backup:/backup alpine sh -ec '
       db=/from/influxdb_data/influxd.bolt
       [ ! -e /backup/complete ] || { echo "STOP: kidde-backup already holds a backup"; exit 1; }
       [ -s "$db" ] || { echo "STOP: no InfluxDB data there; check the volume names"; exit 1; }
       if grep -q authorizationhashedindexv1 "$db"; then echo "STOP: already upgraded"; exit 1; fi
       cp -a /from/. /backup/
       touch /backup/complete
       echo "backup complete"'
   ```

   `kidde-collector_` is the default project name. If you set `COMPOSE_NAME`, use that name; `docker volume ls` lists yours.

1. Update the checkout and start the stack:

   ```bash
   git pull && make dev-up
   ```

   If `git pull` says you are not on a branch, run `git checkout main` first. If it stops on files you edited, it names them: copy your versions somewhere else, run `git checkout HEAD -- <file>` for each, and repeat this step.

1. Open a dashboard and check that it shows both old and new readings. Then delete the backup, and the copy InfluxDB made of its old database. The stack's volumes still hold your API token in plain text, so keep them private:

   ```bash
   docker volume rm kidde-backup
   docker exec kidde_influxdb sh -c 'rm -f /var/lib/influxdb2/influxd.bolt.pre-*-upgrade.backup'
   ```

**To go back**, run `make dev-down`, check out the release you had, and put the backup in place. Readings stored, and dashboards made or changed, since the upgrade are lost:

```bash
docker run --rm \
  -v kidde-collector_kidde_influxdb_data:/to/influxdb_data \
  -v kidde-collector_kidde_influxdb_config:/to/influxdb_config \
  -v kidde-collector_kidde_grafana_data:/to/grafana_data \
  -v kidde-backup:/backup:ro alpine sh -ec '
    [ -e /backup/complete ] || { echo "STOP: kidde-backup holds no complete backup"; exit 1; }
    for v in influxdb_data influxdb_config grafana_data; do
      find "/to/$v" -mindepth 1 -delete
      cp -a "/backup/$v/." "/to/$v/"
    done
    echo "restored"'
```

Then start it again with `make dev-up`.

InfluxDB can't show you a token once it is hashed. If you use the token anywhere else, keep your own copy.

## Temperature is in Fahrenheit; I want Celsius

Temperature is stored as Kidde reports it (°F). Converting only the value breaks the color thresholds — convert the value **and** rescale the thresholds. See [DASHBOARDS.md → Customizing](DASHBOARDS.md#customizing).

## InfluxDB "unauthorized" / "bucket not found" in the logs

The collector logs actionable guidance on 401 (bad token) and 404 (bad org/bucket) and keeps retrying. Fix `KIDDE_COLLECTOR_INFLUXDB_TOKEN` / `_ORG` / `_BUCKET` in your env file and restart.

Any other refusal is logged as `InfluxDB write failed: <status> <reason>: <InfluxDB's message>`. A line InfluxDB could not parse is shown as `'...'`, because it holds the detector's label and serial number, and response headers are never logged. To see the lines being written, set `KIDDE_COLLECTOR_LOG_LEVEL=DEBUG`; those logs hold labels, serial numbers and the raw page of a proxy that answered instead, so remove them before sharing.

## "InfluxDB rejected whole points on a field type conflict" / the container is unhealthy

InfluxDB stores each field with the type of its first write. If Kidde later sends that field as a different type (a boolean where a number was stored, or text), InfluxDB answers `422` and drops **every line** carrying it, so those detectors, alarm fields included, are not written. The collector logs the field name at ERROR and does not count the cycle as landed, so the container reports unhealthy while any detector goes unwritten.

To recover, write the field to a new measurement (`KIDDE_COLLECTOR_MEASUREMENT_DEVICE`), or delete the conflicting field's series from the bucket, then restart.

## "Device … not stored, Kidde sent no usable value"

Kidde sent a flag, alarm or reading of that detector in a form that cannot be stored: a list or text where a number or a yes/no belongs, a number that is not finite. The line names the fields and, in brackets, the form each one came in, never its content. An air-quality score that is missing for a few minutes is ordinary and is not reported. The bad field costs only itself, never the detector's other fields, and the container reports unhealthy until it is usable again. If it goes on, Kidde may have changed its service: [open an issue](https://github.com/luxardolabs/kidde-collector/issues) with the line.

## "the answer is …" / "the answer was cut off"

`the answer is text/html, not JSON`, `the answer is not readable JSON`, `the answer is not valid HTTP`, `the answer was cut off in its headers` and `the answer is over 1048576 bytes` mean that whatever answered at the Kidde address did not send Kidde's records: an outage page, a proxy, or a broken reply. The log never repeats the answer itself. The collector tries again on the next cycle.

## "Device … not written: malformed record"

A device record from Kidde was missing an identity field (`serial_number`, `location_id` or `label`) or held a value InfluxDB cannot store. That one device is skipped; every other device is still written, and the cycle is not counted as landed, so the container reports unhealthy until Kidde returns a complete record.

The same holds for `Skipping a Kidde device record with no usable id`, for `Kidde sent two different device records with id N` (the first is written), and for `Devices of location N not fetched` or `Kidde refused the devices of location N` (the other locations are written).

## Nothing works and I want to see the raw API

Set `KIDDE_COLLECTOR_WRITE_API_DATA=true` to append each cycle's raw Kidde response to `output/api_data_<date>.jsonl` (one JSON object per line, readable by the collector's user only), then inspect it. Turn it back off when done — it's off by default.

## Still stuck?

Open an issue: <https://github.com/luxardolabs/kidde-collector/issues>. Include the collector logs (redact credentials) and your InfluxDB/Grafana versions.
