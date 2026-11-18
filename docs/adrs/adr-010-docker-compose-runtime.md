# ADR-010: Docker Compose runtime with swappable external services

- **Status:** Accepted — partially superseded by [ADR-011](adr-011-self-contained-startup.md) (the `migrate` service and the bind mounts of `files/` were replaced)
- **Date:** 2026-11-17
- **Deciders:** Developer

## Context

From the brief:

- `docker compose up` must start the whole system, including the source simulator and the mock LLM, and both must be replaceable by real instances.
- The source and LLM base URLs must be configurable.
- A real database with migrations, set up with one command.
- Cloud deployment is optional.
- The source must be treated as an external website: *"do not import its code and do not read its `listings.json`"*.

Components to run: PostgreSQL, a migration step, the REST API, the background worker (poller + summary worker + maintenance, [ADR-004](adr-004-scheduler-and-rate-limiting.md)/[ADR-005](adr-005-llm-outbox-budget-and-failure-states.md)), the React frontend, and the two bundled simulators (`files/listing-source` on Node ≥ 18, `files/mock-llm` on Python 3, both dependency-free).

## Decision Drivers

- **Must** start everything with one command on a clean machine with only Docker installed.
- **Must** apply migrations automatically and before the app starts.
- **Must** allow replacing listing-source and mock-LLM with external instances via environment variables only.
- **Must** run the bundled simulators **unchanged** and keep them network-isolated from our code (HTTP only).
- **Should** separate the API from background work so LLM/source problems never affect API latency.
- **Should** start in a deterministic order with health checks, not sleeps.

## Considered Options

### Option 1: Single container/process (API + scheduler threads + migrations at startup)

- **Pros:** Fewest moving parts.
- **Cons:** Background work competes with request handling; uvicorn with multiple workers would run multiple schedulers (breaks the global rate limiter) unless guarded; migrations racing at startup if scaled; less clear operationally. Rejected.

### Option 2: Docker Compose with separate services, one backend image with two entrypoints (chosen)

- **Pros:** Clear responsibilities; `api` can be scaled independently of the single-leader `worker`; one image to build; health-check-driven startup ordering; env-based swapping of external services.
- **Cons:** More services in the compose file (7).

### Option 3: Kubernetes (kind/minikube) / Helm

- **Pros:** Production-like.
- **Cons:** Massive overkill for local development; anyone running it would need extra tooling. Rejected; Compose maps cleanly to k8s/ECS later.

## Decision

`docker-compose.yml` defined seven services (ADR-011 later removed `migrate` and the bind mounts, leaving six):

| Service | Image / build | Role | Depends on |
|---|---|---|---|
| `postgres` | `postgres:17` | Database; named volume `pgdata`; healthcheck `pg_isready` | — |
| `migrate` | `./backend` (backend image) | One-shot: `uv run alembic upgrade head`; `restart: "no"` | `postgres: service_healthy` |
| `api` | `./backend` | `uvicorn app.main:app --host 0.0.0.0 --port 8000`; healthcheck `GET /api/health` | `migrate: service_completed_successfully` |
| `worker` | `./backend` | `python -m app.worker` (poller, summary worker, maintenance; single leader via advisory lock); `DB_POOL_SIZE=20` | `migrate: service_completed_successfully` — **no** `depends_on` on `listing-source`/`mock-llm` (see below) |
| `frontend` | `./frontend` (multi-stage: Node build → `nginx:alpine`) | Serves static build on port 5173; proxies `/api/` → `http://api:8000` | `api: service_healthy` |
| `listing-source` | `node:22-alpine`, mounts `./files/listing-source` read-only | `node listing-source-server.mjs` on 4002; healthcheck `node -e "fetch('http://localhost:4002/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"` | — |
| `mock-llm` | `python:3.13-alpine`, mounts `./files/mock-llm` read-only | `python mock-llm-server.py` on 4001; healthcheck `python3 -c "import urllib.request;urllib.request.urlopen('http://localhost:4001/health',timeout=2)"` | — |

The healthchecks use only the runtime already present in each image (Node's global `fetch`, Python's `urllib`) — no `curl`/`wget` has to be added, and the provided code is not touched.

**No Compose profiles.** All seven services start on `docker compose up` from a clean clone **without a `.env` file** — that is exactly what the brief demands. An earlier draft put `listing-source`/`mock-llm` behind a `local-deps` profile; review showed that Compose does **not** start profiled services unless the profile is active, so a clone without `.env` would have come up without the source and the LLM (and the worker's `depends_on` on disabled services would have failed). The worker deliberately has no `depends_on` on the bundled simulators: it must tolerate an unavailable source or LLM anyway, and that keeps external URLs working with no compose changes.

Configuration:

- All backend settings come from environment variables ([architecture §13](../architecture/architecture.md#13-configuration)), with defaults for the compose network. A `.env.example` documents them; Compose reads `.env` if present.
- **Swapping external services** requires no code change:
  ```bash
  LISTING_SOURCE_URL=http://host.docker.internal:5000 \
  LLM_BASE_URL=https://api.openai.com/v1 LLM_API_KEY=sk-… LLM_MODEL=gpt-4o-mini \
  docker compose up
  ```
  The built-in `listing-source` and `mock-llm` containers keep running but are simply not used. Anyone who does not want them at all can start only our services with `docker compose up postgres migrate api worker frontend` — this works precisely because nothing of ours declares `depends_on` on them.
- Host ports: `5173` (UI, override `UI_PORT`), `8000` (API + `/docs`, override `API_PORT`), `4002` (source + `/control/*`), `4001` (mock LLM + `/control/*`), `5432` (Postgres) — exposed for local debugging and for the chaos checks.
- The bundled simulators are mounted **read-only** and never built into our images: our code cannot import or read `listings.json` by construction.

## Rationale

- Separate `api` and `worker` processes make "LLM problems never affect the user" and "one global rate limiter" structural rather than conventional.
- A one-shot `migrate` service with `service_completed_successfully` is the idiomatic way to guarantee migrations run exactly once before anything else.
- Health-check-based `depends_on` avoids flaky startup ordering.
- Env-only swapping makes replacing the simulators trivial.

## Consequences

### Positive

- `docker compose up` → UI at <http://localhost:5173> in one command.
- Anyone can point at their own source/LLM with environment variables.
- Same image for `migrate`, `api`, `worker` → consistent dependencies, one build.

### Negative

- Seven services; first build takes a minute or two (uv and pnpm caches mitigate).
- `worker` depends on the external services being reachable only at runtime — if a configured URL is wrong, it shows up as `failed` polls (visible, not a crash).

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| Port conflicts on the host machine | Host ports parameterized (`UI_PORT`, `API_PORT`, …) with defaults. |
| `host.docker.internal` not resolvable on Linux | `extra_hosts: ["host.docker.internal:host-gateway"]` on `worker`. |
| A second `worker` replica started accidentally | Advisory-lock leader election — the second replica stays idle ([ADR-004](adr-004-scheduler-and-rate-limiting.md)). A deliberate hot standby is a stretch item, not in the default compose file. |
| Worker starts before the bundled simulators are ready | No `depends_on` by design; first polls may fail (`failed`/`network`) and are retried on the next cycle — visible, never a crash. |
| Stale DB volume after schema changes during development | `docker compose down -v` documented in README. |

## Implementation Notes

- `backend/Dockerfile`: `python:3.13-slim`, copy `uv` binary from `ghcr.io/astral-sh/uv`, `uv sync --frozen --no-dev`, non-root user, `ENV PYTHONUNBUFFERED=1`.
- `frontend/Dockerfile`: `node:22-alpine` + pnpm build → `nginx:alpine` with `nginx.conf` (`try_files $uri /index.html;` for SPA routes, `location /api/ { proxy_pass http://api:8000; }`).
- Local defaults suitable for demos: `POLL_INTERVAL_SECONDS=60` so changes (source default `versionIntervalSeconds=120`) show up within a couple of minutes.
- Cloud deployment is out of scope for v1; the compose layout maps onto a single VM with `docker compose` or onto ECS/Cloud Run services one-to-one.

## Verification

- Clean checkout **without `.env`**: `docker compose up --build` → all seven services start (including `listing-source` and `mock-llm`) and become healthy; `migrate` exited 0; `curl localhost:8000/api/health` → 200; UI loads.
- Swap test: run the source on a different port outside compose, set `LISTING_SOURCE_URL`, restart `worker` → `GET localhost:<port>/control/stats` shows our requests.
- `docker compose up` twice in a row is idempotent (migrations at head, no duplicated data).

## Related Decisions

- [ADR-001](adr-001-python-fastapi-backend.md) — one backend image, two entrypoints.
- [ADR-002](adr-002-postgresql-sqlalchemy-alembic.md) — Alembic migrations.
- [ADR-004](adr-004-scheduler-and-rate-limiting.md) — single-leader worker.
- [ADR-009](adr-009-react-vite-frontend.md) — static frontend behind nginx.

## References

- Compose `depends_on` conditions: <https://docs.docker.com/compose/how-tos/startup-order/>
- uv in Docker: <https://docs.astral.sh/uv/guides/integration/docker/>
- Compose profiles (why they were dropped): <https://docs.docker.com/compose/how-tos/profiles/>

## Revision 1.1 (2026-11-17)

Pre-implementation review:

- **Blocker fixed:** removed the `local-deps` profile — profiled services do not start without an active profile, so `docker compose up` on a clean clone would not have started the source and mock LLM, violating the brief. Removed the worker's `depends_on` on the bundled simulators.
- **Healthchecks:** concrete commands using the images' own runtimes.
- **Ports:** `UI_PORT` / `API_PORT` named consistently with `architecture.md` §13; worker `DB_POOL_SIZE=20`; standby worker marked stretch.
