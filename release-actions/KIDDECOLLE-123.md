# KIDDECOLLE-123

- Anyone who runs a bundled stack (`make dev-up`): InfluxDB moves from 2.7 to 2.10.3 and Grafana from 11.3.0 to 13.4.1. InfluxDB migrates its data on the first start, and InfluxDB 2.7 cannot open it afterwards. Copy the volumes first: docs/TROUBLESHOOTING.md, "Upgrading the bundled InfluxDB and Grafana".
- Anyone who copied the InfluxDB and Grafana services from `compose.yml` still runs the old images, which hold 17 and 10 critical vulnerabilities with a fix available. Move them to `influxdb:2.10.3` and `grafana/grafana:13.4.1` the same way. Name an exact version, never `influxdb:latest`: a pull could then migrate your data without a backup.
- Edits saved in Grafana to one of the two bundled dashboards are replaced, because both changed (CO2 and CO are labelled ppm). Use *Save as* first to keep them.
- Nothing changes for a collector that writes to your own InfluxDB and Grafana.
