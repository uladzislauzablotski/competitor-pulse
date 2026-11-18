from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, StrictStr

from app.diff.model import CompetitorStatus
from app.schemas_base import ApiModel


class AddCompetitorIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: StrictStr


class CompetitorOut(ApiModel):
    id: str
    status: CompetitorStatus
    added_at: datetime
    first_seen_at: datetime | None
    last_polled_at: datetime | None
    last_change_at: datetime | None
    changed_in_last24h: bool = Field(alias="changedInLast24h")
    consecutive_failures: int
