"""PRD-001 / PRD-003 API contract against a real PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.mapping import listing_columns
from app.db.models import Competitor, ListingVersion, Poll
from app.normalize.listing import normalize_listing

pytestmark = pytest.mark.integration


async def test_health(client: AsyncClient) -> None:
    assert (await client.get("/api/health")).json() == {"status": "ok"}


async def test_add_list_get_remove_cycle(client: AsyncClient) -> None:
    created = await client.post("/api/competitors", json={"id": " acme-crm "})
    assert created.status_code == 201
    body = created.json()
    assert body["id"] == "acme-crm"
    assert body["status"] == "pending"
    assert body["changedInLast24h"] is False

    listed = (await client.get("/api/competitors")).json()
    assert [c["id"] for c in listed] == ["acme-crm"]
    assert (await client.get("/api/competitors/acme-crm")).status_code == 200

    assert (await client.delete("/api/competitors/acme-crm")).status_code == 204
    assert (await client.get("/api/competitors")).json() == []
    gone = await client.get("/api/competitors/acme-crm")
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "not_found"
    assert (await client.get("/api/competitors/acme-crm/snapshots")).status_code == 404
    assert (await client.delete("/api/competitors/acme-crm")).status_code == 404


async def test_add_duplicate_is_409(client: AsyncClient) -> None:
    await client.post("/api/competitors", json={"id": "acme-crm"})
    response = await client.post("/api/competitors", json={"id": "acme-crm"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "already_tracked"


@pytest.mark.parametrize("bad", ["", "-acme", "acme crm", "a/b", "x" * 101, "acme%2Fcrm"])
async def test_add_invalid_id_is_422(client: AsyncClient, bad: str) -> None:
    response = await client.post("/api/competitors", json={"id": bad})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_id"


@pytest.mark.parametrize("payload", [{}, {"id": 5}, [], "acme"])
async def test_add_malformed_body_uses_error_envelope(client: AsyncClient, payload: object) -> None:
    response = await client.post("/api/competitors", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_readd_restores_history_and_last_status(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await client.post("/api/competitors", json={"id": "ferry-pay"})
    async with sessionmaker() as session, session.begin():
        row = await session.get(Competitor, "ferry-pay")
        assert row is not None
        row.availability, row.status = "delisted", "delisted"
    await client.delete("/api/competitors/ferry-pay")
    restored = await client.post("/api/competitors", json={"id": "ferry-pay"})
    assert restored.status_code == 201
    assert restored.json()["status"] == "delisted"


async def _seed_polls(sessionmaker: async_sessionmaker[AsyncSession], count: int) -> None:
    now = datetime.now(UTC)
    old = normalize_listing({"title": "Acme", "tagline": "t", "price": "$39/mo", "description": "d"}).listing
    new = normalize_listing({"title": "Acme", "tagline": "t", "price": "$29/mo", "description": "d"}).listing
    async with sessionmaker() as session, session.begin():
        session.add(Competitor(id="acme-crm", added_at=now, next_poll_at=now, last_change_at=now))
        await session.flush()
        v1 = ListingVersion(competitor_id="acme-crm", created_at=now, **listing_columns(old))
        v2 = ListingVersion(competitor_id="acme-crm", created_at=now, **listing_columns(new))
        session.add_all([v1, v2])
        await session.flush()
        same = now - timedelta(minutes=5)
        for i in range(count):
            changed = i == count - 1
            session.add(
                Poll(
                    competitor_id="acme-crm",
                    fetched_at=same if i < 3 else now - timedelta(minutes=10 * (count - i)),
                    outcome="ok",
                    attempts=1,
                    version_id=v2.id if changed else v1.id,
                    prev_version_id=v1.id,
                    change_kind="content" if changed else "none",
                    changed=changed,
                    changed_fields=["price"] if changed else None,
                    summary_status="failed" if changed else "not_needed",
                    summary_error="timeout" if changed else None,
                    summary_attempts=3 if changed else 0,
                )
            )


async def test_snapshots_paginate_without_gaps_on_equal_timestamps(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _seed_polls(sessionmaker, 7)
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": 2}
        if cursor:
            params["before"] = cursor
        response = await client.get("/api/competitors/acme-crm/snapshots", params=params)
        assert response.status_code == 200
        seen.extend(s["fetchedAt"] for s in response.json())
        cursor = response.headers.get("X-Next-Cursor")
        if not cursor:
            break
    assert len(seen) == 7
    assert seen == sorted(seen, reverse=True)


async def test_snapshot_failed_llm_has_reason_changes_and_fallback(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _seed_polls(sessionmaker, 4)
    response = await client.get("/api/competitors/acme-crm/snapshots", params={"changedOnly": "true"})
    [snap] = response.json()
    assert snap["changed"] is True
    assert snap["changes"] == [{"field": "price", "before": "$39/mo", "after": "$29/mo"}]
    assert snap["summary"] is None
    assert snap["summaryStatus"] == "failed"
    assert snap["summaryReason"] == "The AI summary failed after 3 attempts (timeout). The change is shown below."
    assert snap["fallbackSummary"] == "Price dropped from $39/mo to $29/mo (−26%)."
    assert snap["price"] == "$29/mo"


async def test_bad_cursor_is_422(client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    await _seed_polls(sessionmaker, 1)
    response = await client.get("/api/competitors/acme-crm/snapshots", params={"before": "!!!"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_changed_in_last_24h(client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    await _seed_polls(sessionmaker, 1)
    [competitor] = (await client.get("/api/competitors")).json()
    assert competitor["changedInLast24h"] is True


async def test_concurrent_add_of_same_id_gives_one_201_and_one_409(client: AsyncClient) -> None:
    import asyncio

    responses = await asyncio.gather(*(client.post("/api/competitors", json={"id": "race-crm"}) for _ in range(5)))
    codes = sorted(r.status_code for r in responses)
    assert codes == [201, 409, 409, 409, 409]


@pytest.mark.parametrize(
    "path", ["/api/competitors/a%00b", "/api/competitors/%20acme", "/api/competitors/a%00b/snapshots"]
)
async def test_invalid_path_ids_are_404_not_500(client: AsyncClient, path: str) -> None:
    response = await client.get(path)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_405_keeps_allow_header(client: AsyncClient) -> None:
    response = await client.put("/api/competitors")
    assert response.status_code == 405
    assert "GET" in response.headers["allow"]
    assert response.json()["error"]["code"] == "method_not_allowed"


@pytest.mark.parametrize(
    "raw", ["2026-11-17T12:00:00|5", f"2026-11-17T12:00:00+00:00|{2**63}", "2026-11-17T12:00:00+00:00|0"]
)
async def test_naive_or_out_of_range_cursor_is_422(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], raw: str
) -> None:
    import base64

    await _seed_polls(sessionmaker, 1)
    cursor = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    response = await client.get("/api/competitors/acme-crm/snapshots", params={"before": cursor})
    assert response.status_code == 422


async def test_snapshot_ids_are_stable_and_unique(
    client: AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _seed_polls(sessionmaker, 5)
    ids = [s["id"] for s in (await client.get("/api/competitors/acme-crm/snapshots")).json()]
    assert len(ids) == len(set(ids)) == 5
