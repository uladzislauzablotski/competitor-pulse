from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.settings import Settings
from app.main import create_app


def test_settings_defaults_are_valid() -> None:
    settings = Settings(_env_file=None)
    assert settings.source_rate_limit_rps == 4.5
    assert settings.source_base == "http://localhost:4002"


@pytest.mark.parametrize(
    "overrides",
    [
        {"source_rate_limit_rps": 0},
        {"source_rate_min_rps": 5, "source_rate_limit_rps": 4},
        {"poll_lease_seconds": 30},
        {"poll_interval_seconds": 1},
        {"llm_daily_cap": -1},
        {"field_removal_after_polls": 1},
    ],
)
def test_settings_invalid_values_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def test_settings_cap_zero_allowed() -> None:
    assert Settings(_env_file=None, llm_daily_cap=0).llm_daily_cap == 0


def test_unknown_route_uses_error_envelope() -> None:
    client = TestClient(create_app())
    response = client.get("/api/nope")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
