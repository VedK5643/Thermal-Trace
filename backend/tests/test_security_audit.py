import logging
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import settings
from app.integrations.firms import client as firms
from app.services import auth


def test_internal_session_expires_at_deadline(monkeypatch):
    token = auth.create_session("id", "analyst@example.com", "Analyst")
    deadline = auth.get_session(token)["expires_at"]
    monkeypatch.setattr(auth.time, "time", lambda: deadline)
    assert auth.get_session("Bearer " + token) is None
    assert token not in auth.ACTIVE_SESSIONS


@pytest.mark.anyio
async def test_shared_quota_outage(monkeypatch):
    failure = AsyncMock(side_effect=RedisConnectionError("unavailable"))
    monkeypatch.setattr(auth.redis_manager, "_increment_window", failure)
    monkeypatch.setattr(auth, "RATE_LIMIT_TRACKER", {})
    monkeypatch.setattr(settings, "environment", "development")
    for _ in range(auth.ANONYMOUS_AI_QUOTA):
        assert (await auth.check_rate_limit("guest", is_ai_endpoint=True))[0]
    assert not (await auth.check_rate_limit("guest", is_ai_endpoint=True))[0]
    monkeypatch.setattr(settings, "environment", "production")
    with pytest.raises(auth.RateLimitUnavailable):
        await auth.check_rate_limit("guest", is_ai_endpoint=True)


@pytest.mark.anyio
async def test_cors_accepts_app_headers_only():
    from app.main import app

    headers = {"Origin": settings.cors_origins[0], "Access-Control-Request-Method": "POST"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for requested, expected in [("authorization,content-type", 200), ("x-unsupported", 400)]:
            headers["Access-Control-Request-Headers"] = requested
            response = await client.options("/api/v1/auth/login", headers=headers)
            assert response.status_code == expected


@pytest.mark.anyio
async def test_firms_http_errors_and_logs_omit_key(monkeypatch, caplog):
    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(429))
    monkeypatch.setattr(firms.httpx, "AsyncClient",
                        lambda **options: client_class(transport=transport, **options))
    caplog.set_level(logging.INFO, logger="httpx")
    key = "fixture-map-key"
    with pytest.raises(RuntimeError, match="HTTP 429") as error:
        await firms.FIRMSClient(key).fetch_csv()
    assert key not in str(error.value)
    assert key not in caplog.text
