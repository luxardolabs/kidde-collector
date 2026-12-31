# Change Log

The technical, per-version change log lives in **[`app/change_logs/`](app/change_logs/)** — one file per release, named to match the [`VERSION`](VERSION) file exactly.

This is the internal record: what changed, why, the issue IDs it closed, and any deploy steps. For the operator-facing version see **[RELEASE_NOTES.md](RELEASE_NOTES.md)**.

| Version                                   | Notes                                                                                                    |
| ----------------------------------------- | -------------------------------------------------------------------------------------------------------- |
| [2026.12.3](app/change_logs/2026.12.3.md) | An offline detector's active alarm stored and shown, no false error for a missing air-quality score      |
| [2026.12.2](app/change_logs/2026.12.2.md) | Every dependency updated (27 criticals cleared), 17 audit fixes on odd Kidde answers, guards to 0.393.0  |
| [2026.12.1](app/change_logs/2026.12.1.md) | Audit fixes: no lost readings behind a healthy container, clean InfluxDB error lines, guards to 0.390.0  |
| [2026.12.0](app/change_logs/2026.12.0.md) | 11 HIGH OS CVEs cleared, compose logs capped, guards to 0.389.0                                          |
| [2026.11.2](app/change_logs/2026.11.2.md) | Demo emulator matches a real account, guards to 0.368.0, coverage back over its floor                    |
| [2026.11.1](app/change_logs/2026.11.1.md) | Dev stack on the dev host with its own InfluxDB + Grafana, include-list build context, guards to 0.367.0 |
| [2026.11.0](app/change_logs/2026.11.0.md) | apt HIGH CVE cleared, restart/OOM in compose.yml, README de-personalised, guards to 0.344.0              |
| [2026.10.3](app/change_logs/2026.10.3.md) | Adversarial audit (9 fixes), health requires a landed write, 1 CRITICAL + 3 HIGH CVEs cleared            |
| [2026.10.2](app/change_logs/2026.10.2.md) | Adversarial-pass fixes: JSON-only startup logs, URL credential redaction, release-recipe gates           |
| [2026.10.1](app/change_logs/2026.10.1.md) | multidict CVE fix, fleet JSON logging, scanned multi-arch release, guard catch-up                        |
| [2026.10.0](app/change_logs/2026.10.0.md) | Shipped-image CVEs 27 → 0, one compose.yml, commit-identity scrub, guard catch-up                        |
| [2026.09.0](app/change_logs/2026.09.0.md) | Guard catch-up, 3 CVEs cleared, 4 fixes, coverage 41% → 99%, Safety & Power dashboards                   |

Format: [`app/change_logs/writing-guide.md`](app/change_logs/writing-guide.md). Process: `luxarch --doc FLEET-RELEASE-PROCESS`.
