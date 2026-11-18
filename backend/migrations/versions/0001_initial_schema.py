"""Initial schema (architecture §6).

Tables: competitors, listing_versions, partitioned polls, outbox, cache, budget, worker_state.

Revision ID: 0001
Revises:
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = r"""
CREATE TABLE competitors (
    id                     text PRIMARY KEY,
    availability           text        NOT NULL DEFAULT 'never_seen'
                           CHECK (availability IN ('never_seen', 'listed', 'delisted')),
    status                 text        NOT NULL DEFAULT 'pending'
                           CHECK (status IN ('pending', 'active', 'delisted', 'not_found', 'unreachable')),
    added_at               timestamptz NOT NULL,
    removed_at             timestamptz,
    first_seen_at          timestamptz,
    last_polled_at         timestamptz,
    last_change_at         timestamptz,
    next_poll_at           timestamptz NOT NULL,
    consecutive_failures   integer     NOT NULL DEFAULT 0,
    consecutive_not_found  integer     NOT NULL DEFAULT 0,
    missing_streaks        jsonb       NOT NULL DEFAULT '{}'::jsonb,
    current_version_id     bigint
);
CREATE INDEX ix_competitors_due ON competitors (next_poll_at) WHERE removed_at IS NULL;

CREATE TABLE listing_versions (
    id                  bigserial PRIMARY KEY,
    competitor_id       text        NOT NULL REFERENCES competitors (id) ON DELETE CASCADE,
    content_hash        char(64)    NOT NULL,
    title               text,
    tagline             text,
    description         text,
    price_kind          text CHECK (price_kind IN ('amount', 'free', 'unparsed')),
    price_amount_minor  bigint,
    price_currency      text,
    price_period        text,
    price_display       text,
    created_at          timestamptz NOT NULL,
    UNIQUE (competitor_id, content_hash)
);
ALTER TABLE competitors
    ADD CONSTRAINT fk_competitors_current_version
    FOREIGN KEY (current_version_id) REFERENCES listing_versions (id) ON DELETE SET NULL;

CREATE TABLE polls (
    id                bigint GENERATED ALWAYS AS IDENTITY,
    competitor_id     text        NOT NULL,
    fetched_at        timestamptz NOT NULL,
    outcome           text        NOT NULL CHECK (outcome IN ('ok', 'partial', 'not_found', 'failed')),
    http_status       smallint,
    error_kind        text,
    attempts          smallint    NOT NULL,
    latency_ms        integer,
    version_id        bigint,
    prev_version_id   bigint,
    missing_fields    text[],
    change_kind       text        NOT NULL,
    changed           boolean     NOT NULL,
    changed_fields    text[],
    summary_status    text        NOT NULL,
    summary_text      text,
    summary_source    text,
    summary_error     text,
    summary_attempts  smallint    NOT NULL DEFAULT 0,
    PRIMARY KEY (id, fetched_at)
) PARTITION BY RANGE (fetched_at);
CREATE INDEX ix_polls_timeline ON polls (competitor_id, fetched_at DESC, id DESC);
CREATE INDEX ix_polls_changed ON polls (competitor_id, fetched_at DESC, id DESC) WHERE changed;
CREATE TABLE polls_default PARTITION OF polls DEFAULT;

-- Creates monthly partitions polls_YYYY_MM from the current month up to `months_ahead` months ahead.
-- Called by this migration and by the worker's maintenance loop (hourly).
CREATE FUNCTION ensure_poll_partitions(months_ahead integer) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    start_month date := date_trunc('month', now() AT TIME ZONE 'UTC')::date;
    m           date;
    part_name   text;
    created     integer := 0;
BEGIN
    FOR i IN 0..months_ahead LOOP
        m := (start_month + make_interval(months => i))::date;
        part_name := format('polls_%s', to_char(m, 'YYYY_MM'));
        IF to_regclass(part_name) IS NULL THEN
            EXECUTE format(
                'CREATE TABLE %I PARTITION OF polls FOR VALUES FROM (%L) TO (%L)',
                part_name,
                (m::timestamp AT TIME ZONE 'UTC'),
                ((m + interval '1 month')::timestamp AT TIME ZONE 'UTC')
            );
            created := created + 1;
        END IF;
    END LOOP;
    RETURN created;
END;
$$;
SELECT ensure_poll_partitions(3);

CREATE TABLE summary_jobs (
    id               bigserial PRIMARY KEY,
    poll_id          bigint      NOT NULL,
    poll_fetched_at  timestamptz NOT NULL,
    competitor_id    text        NOT NULL,
    from_version_id  bigint      NOT NULL,
    to_version_id    bigint      NOT NULL,
    status           text        NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'running', 'done', 'failed', 'deferred')),
    attempts         smallint    NOT NULL DEFAULT 0,
    next_attempt_at  timestamptz NOT NULL,
    last_error       text,
    created_at       timestamptz NOT NULL
);
CREATE INDEX ix_summary_jobs_due ON summary_jobs (status, next_attempt_at);
CREATE INDEX ix_summary_jobs_open ON summary_jobs (created_at) WHERE status IN ('queued', 'deferred');

CREATE TABLE summary_cache (
    competitor_id   text        NOT NULL,
    from_hash       char(64)    NOT NULL,
    to_hash         char(64)    NOT NULL,
    prompt_version  text        NOT NULL,
    summary_text    text        NOT NULL,
    created_at      timestamptz NOT NULL,
    PRIMARY KEY (competitor_id, from_hash, to_hash, prompt_version)
);

CREATE TABLE llm_usage (
    day    date    PRIMARY KEY,
    calls  integer NOT NULL
);

CREATE TABLE worker_state (
    id                      smallint PRIMARY KEY CONSTRAINT worker_state_single_row CHECK (id = 1),
    leader_id               text        NOT NULL,
    leader_since            timestamptz NOT NULL,
    heartbeat_at            timestamptz NOT NULL,
    paused_until            timestamptz,
    current_rps             real        NOT NULL,
    rate_limited_last_hour  integer     NOT NULL DEFAULT 0
);
"""

DOWNGRADE = """
DROP TABLE IF EXISTS worker_state;
DROP TABLE IF EXISTS llm_usage;
DROP TABLE IF EXISTS summary_cache;
DROP TABLE IF EXISTS summary_jobs;
DROP FUNCTION IF EXISTS ensure_poll_partitions(integer);
DROP TABLE IF EXISTS polls CASCADE;
ALTER TABLE IF EXISTS competitors DROP CONSTRAINT IF EXISTS fk_competitors_current_version;
DROP TABLE IF EXISTS listing_versions;
DROP TABLE IF EXISTS competitors;
"""


def _statements(script: str) -> list[str]:
    """Split on ';' at line ends, keeping $$-quoted function bodies intact (asyncpg runs one statement per call)."""
    statements: list[str] = []
    buffer: list[str] = []
    in_dollar = False
    for line in script.splitlines():
        if line.strip().startswith("--") and not in_dollar:
            continue
        buffer.append(line)
        if line.count("$$") % 2 == 1:
            in_dollar = not in_dollar
        if not in_dollar and line.rstrip().endswith(";"):
            statement = "\n".join(buffer).strip()
            if statement:
                statements.append(statement)
            buffer = []
    if any(line.strip() for line in buffer):
        raise ValueError("SQL script ends with a statement that is not terminated by ';'")
    return statements


def upgrade() -> None:
    for statement in _statements(UPGRADE):
        op.execute(statement)


def downgrade() -> None:
    for statement in _statements(DOWNGRADE):
        op.execute(statement)
