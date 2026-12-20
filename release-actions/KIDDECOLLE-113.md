# KIDDECOLLE-113: container logs are capped

Heads-up for the release notes. Every service in `compose.yml` now logs through one shared block: the `json-file` driver, at most 5 files of 10 MB per container. The values are fixed in `compose.yml`; no `.env.<env>` setting changes them.

- **The block names its driver**, so it replaces whatever log driver the host's Docker daemon defaults to. A daemon that ships to Loki, journald or syslog no longer receives these containers' logs; read them with `docker logs <container>`.
- A `.env.<env>` that sets `LOG_DRIVER`, `LOG_MAX_SIZE` or `LOG_MAX_FILE` is no longer read; the lines can be deleted.

The change takes effect when the containers are recreated (`docker compose up -d`). No image change is needed.
