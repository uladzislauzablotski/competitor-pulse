"""Resilient partition creation and a BRIN index for time-range scans.

- ensure_poll_partitions: one failing month (e.g. rows already in polls_default for that range) no longer
  aborts the creation of the following months; the function returns how many it created and raises a
  WARNING for each month it could not create.
- BRIN on polls(fetched_at): cheap index for "polls in the last hour" (/api/stats) and retention checks.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENSURE_PARTITIONS_V2 = r"""
CREATE OR REPLACE FUNCTION ensure_poll_partitions(months_ahead integer) RETURNS integer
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
            BEGIN
                EXECUTE format(
                    'CREATE TABLE %I PARTITION OF polls FOR VALUES FROM (%L) TO (%L)',
                    part_name,
                    (m::timestamp AT TIME ZONE 'UTC'),
                    ((m + interval '1 month')::timestamp AT TIME ZONE 'UTC')
                );
                created := created + 1;
            EXCEPTION WHEN others THEN
                RAISE WARNING 'could not create partition %: %', part_name, SQLERRM;
            END;
        END IF;
    END LOOP;
    RETURN created;
END;
$$
"""

ENSURE_PARTITIONS_V1 = r"""
CREATE OR REPLACE FUNCTION ensure_poll_partitions(months_ahead integer) RETURNS integer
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
$$
"""


def upgrade() -> None:
    op.execute(ENSURE_PARTITIONS_V2)
    op.execute("CREATE INDEX ix_polls_fetched_at_brin ON polls USING brin (fetched_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_polls_fetched_at_brin")
    op.execute(ENSURE_PARTITIONS_V1)
