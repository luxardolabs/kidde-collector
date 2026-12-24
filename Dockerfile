# =============================================================================
# kidde-collector — multi-stage image (fleet standard)
#   --target production : runtime only (what release / publish-sha push; stacks pin
#                         :VERSION or :sha-<commit>)
#   --target test       : production + the dev group, for `make test` (built locally by
#                         test-build, never pushed; the source is mounted at run).
# All dependency versions (runtime AND dev tooling) come from poetry.lock, so the
# lint/type/test tooling is pinned and reproducible — never an ad-hoc pip install.
# =============================================================================

# ---- Stage 1: builder — resolve + install runtime deps with Poetry ----------
FROM python:3.14-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POETRY_VERSION=2.4.1 \
    POETRY_VIRTUALENVS_CREATE=false \
    POETRY_NO_INTERACTION=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
    && rm -rf /var/lib/apt/lists/*

# Install Poetry with pip (pinned + hash-verified by pip) — not the piped remote installer.
# It lives in its OWN venv so neither it nor its deps (virtualenv, dulwich, …) land in the
# system site-packages the runtime stage copies; POETRY_VIRTUALENVS_CREATE=false still
# installs the app's deps into the system interpreter.
RUN python -m venv /opt/poetry \
    && /opt/poetry/bin/pip install --no-cache-dir "poetry==$POETRY_VERSION"

WORKDIR /app
COPY pyproject.toml poetry.lock* ./
RUN /opt/poetry/bin/poetry install --no-root --only main

# ---- Stage 1b: builder-dev — add the dev group (pytest, coverage; pinned) ----
FROM builder AS builder-dev
RUN /opt/poetry/bin/poetry install --no-root --with dev

# ---- Stage 2: production — lean runtime image ---------------------------------
FROM python:3.14-slim AS production

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# tzdata: the collector runs with TZ set (e.g. America/Chicago) and stamps daily
# capture filenames / timestamps against IANA zones — python:*-slim ships no
# /usr/share/zoneinfo. Kidde uses standard IANA zone names, so tzdata-legacy is
# NOT needed here. `apt-get upgrade` picks up the Debian security fixes released since the
# base image was cut (luxaudit's image leg scans what ships). OS_UPGRADE_DATE (today's UTC date,
# passed by the image block on every build) changes this layer's cache key once a day, so the
# upgrade runs again instead of being served from the build cache.
ARG OS_UPGRADE_DATE
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# Copy installed packages + console scripts from the builder (main deps only)
COPY --from=builder /usr/local/lib/python3.14/site-packages/ /usr/local/lib/python3.14/site-packages/
COPY --from=builder /usr/local/bin/ /usr/local/bin/

# Nothing runs pip at runtime, and pip vendors urllib3/msgpack/setuptools copies that no
# upgrade reaches — drop it from the shipped image.
RUN python -m pip uninstall -y pip

WORKDIR /app

# Non-root runtime user
RUN useradd -m -u 1000 appuser

# Application code (only the package — tests/docs stay out of the runtime image), owned
# by root: the runtime user reads it but cannot rewrite it, so code execution inside the
# process cannot plant a change that survives a restart.
COPY app /app/app

# Only the output dir is the runtime user's: it must exist for a clean-clone build
# (bind-mounted at runtime, but the session cookies, heartbeat and capture reference
# ./output relative to WORKDIR when unmounted).
RUN mkdir -p /app/output && chown appuser:appuser /app/output

# Bytecode built here, as root: the base image ships the standard library without it, Poetry
# installs without compiling, and the runtime user cannot write __pycache__, so without it every
# process (each healthcheck included) recompiles its imports. A library or package .py that does
# not compile is skipped, as pip does; the app's must.
RUN python -m compileall -q -j 0 $(python -c 'import sysconfig; p = sysconfig.get_paths(); print(p["stdlib"], p["purelib"])') || true; python -m compileall -q -j 0 /app

USER appuser

# Build metadata LAST so ARG churn doesn't bust the dependency layers above.
ARG BUILD_VERSION=unknown
ARG BUILD_TIMESTAMP=unknown
ARG BUILD_COMMIT=unknown
ENV KIDDE_COLLECTOR_VERSION=${BUILD_VERSION} \
    KIDDE_COLLECTOR_BUILD_VERSION=${BUILD_VERSION} \
    KIDDE_COLLECTOR_BUILD_TIMESTAMP=${BUILD_TIMESTAMP} \
    BUILD_VERSION=${BUILD_VERSION} \
    BUILD_TIMESTAMP=${BUILD_TIMESTAMP} \
    BUILD_COMMIT=${BUILD_COMMIT}
# OCI-standard image annotations (single canonical set — no custom-key duplicates).
# `.source` is what GHCR reads to auto-link the package to this repo.
LABEL org.opencontainers.image.title="Kidde Collector" \
      org.opencontainers.image.description="Kidde HomeSafe device + air-quality metrics to InfluxDB" \
      org.opencontainers.image.source="https://github.com/luxardolabs/kidde-collector" \
      org.opencontainers.image.url="https://www.luxardolabs.com" \
      org.opencontainers.image.vendor="Luxardo Labs" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.version="${BUILD_VERSION}" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIMESTAMP}"

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD ["python3", "-m", "app.health.check"]

CMD ["python3", "-m", "app.main"]

# ---- Stage 3: test — production + the dev group (pytest, coverage), for `make test`
# The SAME app layers production ships, plus the dev group pinned by poetry.lock. Tests and
# config are NOT baked: the test block mounts the current source read-only, so a code edit
# needs no rebuild and the suite never runs stale code.
FROM production AS test

USER root
COPY --from=builder-dev /usr/local/lib/python3.14/site-packages/ /usr/local/lib/python3.14/site-packages/
COPY --from=builder-dev /usr/local/bin/ /usr/local/bin/
USER appuser
