# KIDDECOLLE-64

Tell operators in the release notes:

- A container that reported healthy can now report unhealthy, because it was losing readings. The log line says which: `InfluxDB did not acknowledge the write` (the InfluxDB URL reaches a web page or a sign-in proxy), `Devices of location N not fetched`, `Kidde sent two different device records` or `Skipping a Kidde device record`.
- `KIDDE_COLLECTOR_INFLUXDB_URL` and `KIDDE_COLLECTOR_API_BASE_URL` are refused at startup when they hold credentials, a query or a fragment: use `http(s)://host:port` with an optional path. Credentials in the InfluxDB URL never worked beside the token. If a URL holding a password was ever set, that password can be in the old container logs: change it.
- Raw captures (`KIDDE_COLLECTOR_WRITE_API_DATA=true`) are created readable by the collector's user only. Captures from earlier days keep their old mode: delete them or `chmod 600 output/api_data_*.jsonl`.
- `InfluxDB write failed` and `InfluxDB health check failed` log lines give the status, the reason and InfluxDB's own message only, never response headers or the rejected line (label, serial number). A server that answers the startup check with an error is logged as `InfluxDB health check failed`, not `InfluxDB connection failed`. Change an alert that matches the old text, such as `HTTP response body`.
