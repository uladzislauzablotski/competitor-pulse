from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.api_deps import ClockDep, SessionDep, SettingsDep
from app.competitors.service import CompetitorService
from app.snapshots.schemas import SnapshotOut
from app.snapshots.service import SnapshotService

router = APIRouter(prefix="/api/competitors", tags=["snapshots"])


@router.get("/{competitor_id}/snapshots")
async def list_snapshots(
    competitor_id: str,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    before: Annotated[str | None, Query(max_length=200)] = None,
    changed_only: Annotated[bool, Query(alias="changedOnly")] = False,
) -> list[SnapshotOut]:
    await CompetitorService(session, clock).get_tracked(competitor_id)  # 404 for unknown or removed (B-18)
    page = await SnapshotService(session, settings, clock).list(
        competitor_id, limit=limit, before=before, changed_only=changed_only
    )
    if page.next_cursor:
        response.headers["X-Next-Cursor"] = page.next_cursor
    return page.items
