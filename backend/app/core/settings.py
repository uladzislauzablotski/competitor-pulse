"""Application settings (architecture §13). Validated at startup; invalid values abort startup."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal, Self

from pydantic import AnyHttpUrl, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+asyncpg://pulse:pulse@localhost:5432/pulse"
    db_pool_size: int = Field(default=10, ge=2)

    listing_source_url: AnyHttpUrl = AnyHttpUrl("http://localhost:4002")
    source_rate_limit_rps: float = Field(default=4.5, gt=0)
    source_rate_min_rps: float = Field(default=0.2, gt=0)
    source_timeout_seconds: float = Field(default=15, gt=0)
    source_max_attempts: int = Field(default=3, ge=1, le=10)
    source_max_concurrency: int = Field(default=32, ge=1)

    poll_interval_seconds: float = Field(default=60, ge=5)
    poll_lease_seconds: float = Field(default=600, gt=0)
    not_found_max_interval_seconds: float = Field(default=21600, gt=0)
    unreachable_after_failures: int = Field(default=5, ge=1)
    field_removal_after_polls: int = Field(default=3, ge=2)

    llm_base_url: AnyHttpUrl = AnyHttpUrl("http://localhost:4001/v1")
    llm_api_key: str = "dummy"
    llm_model: str = Field(default="mock-llm", min_length=1)
    llm_timeout_seconds: float = Field(default=20, gt=0)
    llm_max_attempts: int = Field(default=3, ge=1, le=10)
    llm_daily_cap: int = Field(default=2000, ge=0)
    llm_max_summary_chars: int = Field(default=600, ge=50)
    llm_max_concurrency: int = Field(default=4, ge=1)
    summary_templates_enabled: bool = True

    retention_days: int = Field(default=90, ge=90)  # the product brief requires at least 90 days of history
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @model_validator(mode="after")
    def _cross_field_rules(self) -> Self:
        if self.source_rate_min_rps > self.source_rate_limit_rps:
            raise ValueError("SOURCE_RATE_MIN_RPS must be <= SOURCE_RATE_LIMIT_RPS")
        if self.poll_lease_seconds <= self.source_timeout_seconds * self.source_max_attempts:
            raise ValueError("POLL_LEASE_SECONDS must exceed SOURCE_TIMEOUT_SECONDS * SOURCE_MAX_ATTEMPTS")
        if self.not_found_max_interval_seconds < self.poll_interval_seconds:
            raise ValueError("NOT_FOUND_MAX_INTERVAL_SECONDS must be >= POLL_INTERVAL_SECONDS")
        return self

    @property
    def source_base(self) -> str:
        return str(self.listing_source_url).rstrip("/")

    @property
    def llm_base(self) -> str:
        return str(self.llm_base_url).rstrip("/")


@lru_cache
def get_settings() -> Settings:
    return Settings()
