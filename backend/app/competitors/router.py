from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.api_deps import ClockDep, SessionDep
from app.competitors.schemas import AddCompetitorIn, CompetitorOut
from app.competitors.service import CompetitorService

router = APIRouter(prefix="/api/competitors", tags=["competitors"])


@router.get("")
async def list_competitors(session: SessionDep, clock: ClockDep) -> list[CompetitorOut]:
    return await CompetitorService(session, clock).list()


@router.post("", status_code=status.HTTP_201_CREATED)
async def add_competitor(body: AddCompetitorIn, session: SessionDep, clock: ClockDep) -> CompetitorOut:
    return await CompetitorService(session, clock).add(body.id)


@router.get("/{competitor_id}")
async def get_competitor(competitor_id: str, session: SessionDep, clock: ClockDep) -> CompetitorOut:
    return await CompetitorService(session, clock).get(competitor_id)


@router.delete("/{competitor_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_competitor(competitor_id: str, session: SessionDep, clock: ClockDep) -> Response:
    await CompetitorService(session, clock).remove(competitor_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
