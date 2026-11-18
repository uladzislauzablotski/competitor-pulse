# ADR-001: Python 3.13 + FastAPI backend with strict typing

- **Status:** Accepted
- **Date:** 2026-11-17
- **Deciders:** Backend developer (project author)

## Context

The backend can be written in any mainstream server stack; the realistic candidates were **TypeScript (Node.js)**, **Go** and **Python**. Whatever the language, the code must have **disciplined typing** at every boundary. Most of the design weight is on the backend: persistence, scheduling, and LLM integration. The first version was deliberately small.

What the backend actually has to do:

- Serve a small REST API (`/api/competitors`, `/api/competitors/:id/snapshots`).
- Run a long-lived **scheduler** that issues rate-limited HTTP requests to a hostile source (slow responses of 8 s, hangs of 60 s, HTML 5xx bodies, `429` with `Retry-After`).
- Run an **outbox consumer** that calls an OpenAI-compatible LLM with real timeouts and retries.
- Persist everything in a relational database with **migrations runnable in one command**.
- Contain a large amount of **pure parsing/normalization logic** (price strings in four formats, HTML entities, whitespace noise) that must be exhaustively unit-tested.

All of the above is I/O-bound, highly concurrent, and long-running. CPU work is negligible.

The developer is most productive in Python and has years of production experience with FastAPI, async patterns, uv and pytest.

## Decision Drivers

- **Must** have disciplined typing — typed boundaries everywhere, not just annotations here and there.
- **Must** have a mature async HTTP client with first-class timeout control (the source hangs for 60 s).
- **Must** have an established migration tool.
- **Should** maximize delivery speed and correctness for a small first version — familiarity matters more than marginal language advantages.
- **Should** make the pure domain logic (normalize/diff) trivially testable.
- **Should** produce an OpenAPI description for free (helps the frontend and anyone exploring the API).
- **Nice:** the same container image can run both `api` and `worker` processes ([ADR-010](adr-010-docker-compose-runtime.md)).

## Considered Options

### Option 1: TypeScript — Fastify (or Express) + Drizzle/Prisma + zod

- **Pros:**
  - One language across frontend and backend; API types could be shared.
  - Excellent async model for I/O-bound work; `fetch`/undici with `AbortSignal.timeout`.
  - zod gives runtime validation and static types from one schema.
- **Cons:**
  - Lower personal velocity for this developer → more time spent on tooling instead of design.
  - Shared types between frontend and backend are a nice-to-have here (two views, four endpoints) — not decisive.
  - Prisma's migration story is good, but partitioned tables ([ADR-006](adr-006-history-storage-and-retention.md)) require raw SQL migrations in either ORM anyway.

### Option 2: TypeScript — NestJS

- **Pros:** Opinionated structure, DI, built-in scheduling module, decorators for validation.
- **Cons:** Heavy framework for four endpoints and two background loops; its scheduler (`@nestjs/schedule`) is cron-based and doesn't fit a DB-driven `next_poll_at` design ([ADR-004](adr-004-scheduler-and-rate-limiting.md)); more boilerplate per feature.

### Option 3: Go — net/http or chi + sqlc/pgx + golang-migrate

- **Pros:** Single static binary, superb concurrency primitives (goroutines + `context.WithTimeout`), very strong typing, low memory — would be an excellent production choice for a 6,000-competitor poller.
- **Cons:** More code per feature (JSON handling of a deliberately messy source is verbose), slower iteration on the normalization rules, weaker developer familiarity → the highest delivery risk of the three.

### Option 4: Python 3.13 — FastAPI + Pydantic v2 + SQLAlchemy 2 (async) + httpx, enforced by mypy `--strict`

- **Pros:**
  - Highest developer velocity on exactly this stack.
  - FastAPI + Pydantic v2: request/response validation and OpenAPI generated from typed models; routers stay thin.
  - `asyncio` + httpx give explicit, layered timeouts (`connect`, `read`, `write`, `pool`) and cancellation — exactly what the 60 s hang needs.
  - SQLAlchemy 2.0's `Mapped[...]` typed ORM + Alembic for migrations.
  - Python's string handling (`html.unescape`, `re`, `decimal.Decimal`) is ideal for the normalization layer.
  - mypy `--strict` + pydantic plugin makes typing a *gate*, not a suggestion.
- **Cons:**
  - The frontend is TypeScript, so API types are duplicated across languages (mitigated by generating TS types from OpenAPI, optional).
  - The GIL is irrelevant for I/O-bound work, but the question comes up; the answer is in the Rationale.

## Decision

We will build the backend in **Python 3.13** with **FastAPI**, **Pydantic v2**, **SQLAlchemy 2.0 (async, asyncpg)**, **Alembic**, **httpx**, managed by **uv**, linted/formatted by **ruff**, and type-checked by **mypy in `--strict` mode** with the pydantic plugin. Typing is enforced as a quality gate (a documented command run before every commit), not left to convention.

## Rationale

1. **Risk is in design, not in language.** The difficult parts of this system are normalization of a hostile source, rate limiting, the LLM outbox and the capacity trade-offs. A stack the developer knows deeply leaves the most time for those.
2. **"Disciplined typing" is achievable and verifiable in Python** with mypy `--strict`: no implicit `Any`, all functions annotated, no untyped calls, generics checked. Combined with Pydantic at every I/O boundary (HTTP in, HTTP out, settings, LLM response), the typed surface is as strict as zod + `strict: true` TypeScript.
3. **The workload is I/O-bound.** Thousands of concurrent waits on sockets are what asyncio is designed for; the GIL does not limit throughput at 4.5 requests per second.
4. **Fit with the local simulators.** The mock LLM speaks the OpenAI shape — trivial to call with httpx.

## Consequences

### Positive

- Fast, confident delivery on a well-known stack.
- One container image runs both the `api` (uvicorn) and the `worker` (asyncio loops) entrypoints.
- Pure modules (`app/normalize`, `app/diff`) are plain typed functions → table-driven pytest tests with no fixtures.
- OpenAPI at `/docs` makes the API easy to explore.

### Negative

- Two type systems (Python backend, TypeScript frontend). The API contract is the integration point; drift is possible.
- mypy `--strict` adds friction with libraries that ship weak stubs.

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| `Any` leaks in through JSON from the source or the LLM | Raw JSON is typed as `object`/`Mapping[str, object]` and narrowed explicitly in `app/normalize`; LLM responses parsed through a Pydantic model; `disallow_any_expr` is *not* enabled (too noisy), but `warn_return_any`, `disallow_untyped_defs`, `disallow_any_generics` are (via `strict`). |
| Frontend/backend contract drift | Frontend `src/types/api.ts` mirrors the Pydantic response models; an integration test asserts the snapshot JSON shape; optional `openapi-typescript` generation. |
| Blocking call accidentally used inside async code | ruff rules `ASYNC` enabled; httpx `AsyncClient` only; no `requests`/`time.sleep` in `app/`. |

## Implementation Notes

`backend/pyproject.toml` (sketch):

```toml
[project]
name = "competitor-pulse"
requires-python = ">=3.13"
dependencies = [
  "fastapi", "uvicorn[standard]", "pydantic>=2", "pydantic-settings",
  "sqlalchemy[asyncio]>=2", "asyncpg", "alembic", "httpx",
]

[dependency-groups]
dev = ["pytest", "pytest-asyncio", "respx", "mypy", "ruff"]

[tool.mypy]
strict = true
plugins = ["pydantic.mypy"]
python_version = "3.13"

[tool.pydantic-mypy]
init_forbid_extra = true
init_typed = true
warn_required_dynamic_aliases = true

[tool.ruff]
target-version = "py313"
line-length = 100

[tool.ruff.lint]
select = ["E", "F", "I", "B", "UP", "ASYNC", "SIM", "RUF", "ANN"]
```

Typing conventions:

- Domain value objects are `@dataclass(frozen=True, slots=True)` (e.g. `CanonicalListing`, `Price`, `FieldChange`).
- Closed sets are `enum.StrEnum` (`PollOutcome`, `ChangeKind`, `SummaryStatus`, `SummaryError`, `CompetitorStatus`, `Availability`) — the same string values are used in the DB and the API.
- API errors share one envelope `{"error": {"code", "message", "details"?}}`; a global handler converts FastAPI's `RequestValidationError` into `422 validation_error` so no `{"detail": …}` body ever leaks (`architecture.md` §10).
- API schemas are Pydantic models with `alias_generator=to_camel` and `populate_by_name=True` → camelCase JSON, snake_case Python.
- Settings via `pydantic-settings` `BaseSettings` with typed fields and defaults matching `architecture.md` §13.
- Layering: `router → service → repository`; routers never touch the session directly; services raise domain exceptions; routers map them to HTTP.

Commands (also in the README and `Makefile`):

```bash
cd backend && uv run ruff check . && uv run ruff format --check .
cd backend && uv run mypy app
cd backend && uv run pytest -q
```

## Verification

- `uv run mypy app` exits 0 with `strict = true` — run on every change.
- `grep -rn ": Any" backend/app` returns nothing except documented, narrowed boundaries.
- `/docs` renders the OpenAPI schema with the `Snapshot` model matching `architecture.md` §10.

## Related Decisions

- [ADR-002](adr-002-postgresql-sqlalchemy-alembic.md) — persistence stack chosen to fit this language choice.
- [ADR-004](adr-004-scheduler-and-rate-limiting.md) — asyncio-based scheduler.
- [ADR-009](adr-009-react-vite-frontend.md) — TypeScript on the frontend.
- [ADR-010](adr-010-docker-compose-runtime.md) — one image, two entrypoints.

## References

- Product brief ([`docs/brief.md`](../brief.md)).
- mypy strict mode: <https://mypy.readthedocs.io/en/stable/command_line.html#cmdoption-mypy-strict>
- Pydantic mypy plugin: <https://docs.pydantic.dev/latest/integrations/mypy/>
- SQLAlchemy 2.0 typed ORM: <https://docs.sqlalchemy.org/en/20/orm/declarative_tables.html>

## Revision 1.1 (2026-11-17)

Pre-implementation review: added `SummaryError` and `Availability` to the typed enums (availability model) and the global validation-error handler that keeps every error in the `{"error": …}` envelope. The language decision itself is unchanged.
