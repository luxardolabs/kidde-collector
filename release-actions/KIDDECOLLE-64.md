# KIDDECOLLE-64

Tell operators in the release notes:

- A container that reported healthy can now report unhealthy, because it was losing readings. The log line says which: `InfluxDB did not acknowledge the write` (the InfluxDB URL reaches a web page or a sign-in proxy), `Devices of location N not fetched`, `Kidde sent two different device records` or `Skipping a Kidde device record`.
- An InfluxDB URL with an unencoded `/`, `?` or `#` in its password is refused at startup: percent-encode it. If a mistyped URL holding a password was ever used, that password is in the old container logs: change it.
- Raw captures (`KIDDE_COLLECTOR_WRITE_API_DATA=true`) are created readable by the collector's user only. Captures from earlier days keep their old mode: delete them or `chmod 600 output/api_data_*.jsonl`.
