# Release Notes

Operator-facing release notes live in **[`app/release_notes/`](app/release_notes/)** — one file per release, named to match the [`VERSION`](VERSION) file exactly.

These describe what someone running this collector would actually notice. For the technical record — issue IDs, refactors, deploy steps — see **[CHANGELOG.md](CHANGELOG.md)**.

| Version                                     | Highlights                                                                            |
| ------------------------------------------- | ------------------------------------------------------------------------------------- |
| [2026.12.3](app/release_notes/2026.12.3.md) | Alarms shown even when the detector is offline, false errors fixed                    |
| [2026.12.2](app/release_notes/2026.12.2.md) | Security updates (back up first), no alarm lost behind a healthy check                |
| [2026.12.1](app/release_notes/2026.12.1.md) | Tells you when readings are being lost, passwords and device details kept out of logs |
| [2026.12.0](app/release_notes/2026.12.0.md) | Security update, logs that cannot fill your disk                                      |
| [2026.11.2](app/release_notes/2026.11.2.md) | Demo dashboards fill in                                                               |
| [2026.11.1](app/release_notes/2026.11.1.md) | Leaner image, plain commands for running it yourself                                  |
| [2026.11.0](app/release_notes/2026.11.0.md) | Security update, built-in restart behaviour, cleaner screenshots                      |
| [2026.10.3](app/release_notes/2026.10.3.md) | Security update, honest health check, gentler on your Kidde account                   |
| [2026.10.2](app/release_notes/2026.10.2.md) | Structured startup logs, database passwords kept out of logs                          |
| [2026.10.1](app/release_notes/2026.10.1.md) | Security update, structured logs                                                      |
| [2026.10.0](app/release_notes/2026.10.0.md) | Security update (27 vulnerabilities closed), leaner image, one compose file           |
| [2026.09.0](app/release_notes/2026.09.0.md) | Smoke/CO/battery on the dashboards, security update, health-check fix                 |

Format: [`app/release_notes/writing-guide.md`](app/release_notes/writing-guide.md).

> **Surface badges.** This collector is headless — no web UI, so no badge registry to register against, which is the supported headless shape (`luxarch --emit release-notes-guide`). Lines carry plain-text operator-surface labels for the two things an operator actually experiences: `Collector` (the running service) and `Dashboards` (the Grafana dashboards it feeds). Config values and ports stay un-backticked so they are never mistaken for a surface.
