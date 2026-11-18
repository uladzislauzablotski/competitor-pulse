"""ORM models (architecture §6). DDL lives in Alembic migrations — `polls` is range-partitioned there."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    REAL,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Competitor(Base):
    __tablename__ = "competitors"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    availability: Mapped[str] = mapped_column(Text, default="never_seen")
    status: Mapped[str] = mapped_column(Text, default="pending")
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_change_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_poll_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_not_found: Mapped[int] = mapped_column(Integer, default=0)
    missing_streaks: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    current_version_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("listing_versions.id", use_alter=True, name="fk_competitors_current_version")
    )


class ListingVersion(Base):
    __tablename__ = "listing_versions"
    __table_args__ = (UniqueConstraint("competitor_id", "content_hash"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    competitor_id: Mapped[str] = mapped_column(Text, ForeignKey("competitors.id", ondelete="CASCADE"))
    content_hash: Mapped[str] = mapped_column(String(64))
    title: Mapped[str | None] = mapped_column(Text)
    tagline: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    price_kind: Mapped[str | None] = mapped_column(Text)
    price_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    price_currency: Mapped[str | None] = mapped_column(Text)
    price_period: Mapped[str | None] = mapped_column(Text)
    price_display: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Poll(Base):
    __tablename__ = "polls"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    competitor_id: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    error_kind: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(SmallInteger)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    version_id: Mapped[int | None] = mapped_column(BigInteger)
    prev_version_id: Mapped[int | None] = mapped_column(BigInteger)
    missing_fields: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    change_kind: Mapped[str] = mapped_column(Text)
    changed: Mapped[bool] = mapped_column(Boolean)
    changed_fields: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    summary_status: Mapped[str] = mapped_column(Text)
    summary_text: Mapped[str | None] = mapped_column(Text)
    summary_source: Mapped[str | None] = mapped_column(Text)
    summary_error: Mapped[str | None] = mapped_column(Text)
    summary_attempts: Mapped[int] = mapped_column(SmallInteger, default=0)


class SummaryJob(Base):
    __tablename__ = "summary_jobs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    poll_id: Mapped[int] = mapped_column(BigInteger)  # no FK: would block DROP PARTITION
    poll_fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    competitor_id: Mapped[str] = mapped_column(Text)
    from_version_id: Mapped[int] = mapped_column(BigInteger)
    to_version_id: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text, default="queued")
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SummaryCache(Base):
    __tablename__ = "summary_cache"

    competitor_id: Mapped[str] = mapped_column(Text, primary_key=True)
    from_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    to_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    prompt_version: Mapped[str] = mapped_column(Text, primary_key=True)
    summary_text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LlmUsage(Base):
    __tablename__ = "llm_usage"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer)


class WorkerState(Base):
    __tablename__ = "worker_state"
    __table_args__ = (CheckConstraint("id = 1", name="worker_state_single_row"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    leader_id: Mapped[str] = mapped_column(Text)
    leader_since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_rps: Mapped[float] = mapped_column(REAL)
    rate_limited_last_hour: Mapped[int] = mapped_column(Integer, default=0)
