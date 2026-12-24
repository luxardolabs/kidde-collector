# KIDDECOLLE-121

Tell operators who deploy with `make prod-*`:

- `make prod-up`, `prod-down` and `prod-restart` still drive this machine's stack. `prod-sync`, `prod-deploy`, `prod-ps`, `prod-logs` and `prod-health` act on the remote node. `prod-init`, `prod-status`, `prod-logs-remote` and `prod-rollback` are removed; `prod-deploy` creates the data directory, and docs/DEPLOYMENT.md has the rollback steps.
- Before the first remote deploy, set `ENV_FILE=.env`, `OUTPUT_VOLUME=./output` and `REGISTRY=ghcr.io` in `.env.prod` (or keep a private registry and set `PROD_IMAGE` to match). An `OUTPUT_VOLUME` outside the deploy dir must exist on the node, owned by uid 1000.
- `prod-deploy` deploys the checkout's own `VERSION` and rewrites `TAG` in `.env.prod`; it does not deploy the `TAG` set there. To roll back, use the steps in docs/DEPLOYMENT.md, not `prod-deploy` with an older `TAG`.
- After it, delete the `.env.prod` left in the node's deploy dir: nothing reads it, and it holds credentials.
- The ERROR line for an InfluxDB field type conflict (422) still names the field as `(field <name>)` and no longer ends with InfluxDB's own message: change an alert that matches those words. A 422 that names no field the collector wrote is logged as `InfluxDB write failed`, not as a type conflict with `(field unknown)`.
