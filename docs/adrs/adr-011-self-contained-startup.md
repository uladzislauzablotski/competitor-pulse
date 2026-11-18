# ADR-011: Self-contained startup: bundled simulators baked into images, migrations on service start

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Developer
- **Supersedes:** [ADR-010](adr-010-docker-compose-runtime.md) in part: the `migrate` one-shot service and the read-only bind mounts of `files/`. The rest of ADR-010 still applies: the services, swappable URLs, no `depends_on` on the bundled simulators, and ports bound to `127.0.0.1`.

## Context

ADR-010 ran the bundled `listing-source` and `mock-llm` from **read-only bind mounts** of `files/`. Migrations ran in a **one-shot `migrate` service**, and `api` and `worker` waited for it with `service_completed_successfully`.

During local testing on macOS (Docker Desktop 29.6, Compose v5.3.1), a repeated `make up` hung for minutes at `Container …-migrate-1 Starting`. The investigation found two problems:

1. **Docker Desktop's host file sharing got stuck.** The `mock-llm` server was already in memory and kept answering. But every new process that touched the bind-mounted `/srv` hung in uninterruptible I/O (`D` state). Over time 260+ healthcheck processes piled up, the container became `unhealthy`, and `docker compose exec` into it hung. A Docker Desktop restart was the only way out. Our healthchecks ran in a bind-mounted working directory, so bind mounts made the stack depend on how well the host shares files.
2. **The one-shot container is fragile and looks broken.** It stays in `docker compose ps -a` as `Exited (0)`, which people often read as a failure. Every `up` re-runs it. A run that hangs or is slow blocks both `api` and `worker`, because both depend on it through `service_completed_successfully`.

People will clone the repository and run `docker compose up` on machines we do not control: macOS with Docker Desktop or OrbStack, Linux with SELinux, Windows. Startup must not depend on host file sharing, and it must survive being run any number of times.

## Decision Drivers

- `docker compose up` works on a clean clone, and again on an already running stack, with no manual steps.
- No runtime dependency on host file sharing (virtiofs/gRPC-FUSE stalls, SELinux labels, Windows paths).
- The bundled simulators still run **unchanged** and stay isolated from our code (hard rule 1).
- Migrations are applied exactly once even when several processes start at the same moment.
- Fewer moving parts and no exited containers that look like a failure.

## Considered Options

### Bundled simulators

1. **Bind mounts** (ADR-010). No build step. Depends on host file sharing at runtime: the failure above, plus SELinux needs `:z`.
2. **Build tiny images from `files/` (chosen).** `build.context: ./files/<service>` plus a `dockerfile_inline` that `COPY`s the files into `node:22-alpine` / `python:3.13-alpine` and runs as a non-root user. The files are read once at build time. Nothing is added to `files/`.
3. **Publish pre-built images.** Needs a registry, and nobody can see what runs.

### Migrations

1. **One-shot `migrate` service** (ADR-010). Idiomatic in Compose, but has the problems above.
2. **Only `api` migrates on start, and `worker` depends on `api` being healthy.** Simple, but it couples the worker to the api's health.
3. **Both `api` and `worker` run `alembic upgrade head` on start, serialised by a Postgres advisory lock (chosen).** `migrations/env.py` takes `pg_advisory_xact_lock(MIGRATION_LOCK_KEY)` inside the migration transaction. The second process waits, then reads the committed `alembic_version` and does nothing. The two services start in any order and do not depend on each other.
4. **Migrate inside the application code at startup.** This mixes deployment with request handling and hides failures from `alembic` tooling.

## Decision Outcome

- `listing-source` and `mock-llm` are **built** from `./files/listing-source` and `./files/mock-llm` with inline Dockerfiles. There are no bind mounts. To use other fixtures, edit them and `make up` (which rebuilds), or point `LISTING_SOURCE_URL` at your own instance.
- The `migrate` service is removed. `api` runs `alembic upgrade head && exec uvicorn …`, and `worker` runs `alembic upgrade head && exec python -m app.worker`. Both depend only on `postgres: service_healthy`. The api healthcheck has `start_period: 30s`.
- `migrations/env.py` serialises concurrent upgrades with a transaction-scoped advisory lock. Its key is different from the worker's leader-lock key.
- `docker compose up` starts **six** services.

## Consequences

**Positive**

- Startup no longer depends on Docker Desktop file sharing, SELinux labels or host paths.
- Running `up` repeatedly is a no-op. There is no `Exited` container, and no service blocks another.
- Scaling `api` to several replicas stays safe: migrations are serialised by the lock.
- Hard rule 1 still holds by construction. The simulator files go into **their own** images, never into the backend image.

**Negative / accepted**

- Changing a file under `files/` requires a rebuild (`make up` always passes `--build`).
- A failed migration now shows up as the `api` or `worker` container restarting, with the alembic error in its logs, instead of a separate `migrate` container exiting with an error.
- The first poll can start a moment later, because the worker runs a (no-op) migration first. It takes about 1 s.

## Verification

- A clean copy of the repository (no `.env`, no volumes): `docker compose up --build -d --wait` brings all six services up and healthy, and `/api/health` returns 200.
- A second `docker compose up --build -d --wait` on the running stack finishes in seconds.
- `docker compose restart api worker` (both migrate at the same moment) starts both without errors.
- `scripts/live_test.py` O-03: `alembic upgrade head` inside the running api is a no-op.
