# KIDDECOLLE-121

Tell operators who deploy with `make prod-*`:

- `make prod-up`, `prod-down` and `prod-restart` still drive this machine's stack. `prod-sync`, `prod-deploy`, `prod-ps`, `prod-logs` and `prod-health` act on the remote node. `prod-init`, `prod-status`, `prod-logs-remote` and `prod-rollback` are removed; `prod-deploy` creates the data directory, and docs/DEPLOYMENT.md has the rollback steps.
- Before the first remote deploy, set `ENV_FILE=.env`, `OUTPUT_VOLUME=./output` and `REGISTRY=ghcr.io` in `.env.prod` (or keep a private registry and set `PROD_IMAGE` to match). An `OUTPUT_VOLUME` outside the deploy dir must exist on the node, owned by uid 1000.
- After it, delete the `.env.prod` left in the node's deploy dir: nothing reads it, and it holds credentials.
- The ERROR line for an InfluxDB field type conflict (422) reads differently: an alert that matches `(field <name>)` must match the field name in InfluxDB's own message.
