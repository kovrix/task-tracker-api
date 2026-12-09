"""/health: 200 ok/degraded; 503 лише коли лежить Postgres.

Недоступність справжня: Redis чи Postgres на порту, де ніхто не слухає (відмова з'єднання), а
«мовчазна» залежність це підвішена проба, обрізана таймаутом.
"""

import asyncio
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from conftest import RateLimitConfig
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from task_tracker_api import db, health
from task_tracker_api.api import app
from task_tracker_api.deps import get_rate_limiter
from task_tracker_api.ratelimit import RateLimiter

DEAD_REDIS = "async+redis://127.0.0.1:1/0"
DEAD_POSTGRES = "postgresql+asyncpg://user:secret-pass@127.0.0.1:1/dbname"
UP = {"postgres": "ok", "redis": "ok"}


@pytest.fixture
def dead_redis() -> Iterator[None]:
    app.dependency_overrides[get_rate_limiter] = lambda: RateLimiter(DEAD_REDIS)
    yield
    app.dependency_overrides.pop(get_rate_limiter, None)


@pytest.fixture
def dead_postgres(
    monkeypatch: pytest.MonkeyPatch,
    patched_session_local: async_sessionmaker[AsyncSession],  # щоб підмінити ПІСЛЯ нього
) -> None:
    del patched_session_local
    engine = create_async_engine(DEAD_POSTGRES)
    monkeypatch.setattr(db, "SessionLocal", async_sessionmaker(engine))


async def test_everything_up_is_ok(pg_client: AsyncClient) -> None:
    response = await pg_client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": UP}


@pytest.mark.usefixtures("dead_redis")
async def test_redis_down_is_degraded_but_still_200(
    pg_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="task_tracker_api.ratelimit")

    response = await pg_client.get("/health")

    assert response.status_code == 200  # інакше балансувальник вивів би з ротації всі репліки
    assert response.json() == {
        "status": "degraded",
        "checks": {"postgres": "ok", "redis": "down"},
    }
    assert "Сховище лічильників не відповідає" in caplog.text


@pytest.mark.usefixtures("dead_postgres")
async def test_postgres_down_is_503(
    pg_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="task_tracker_api.health")

    response = await pg_client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "down", "checks": {"postgres": "down", "redis": "ok"}}
    assert "Postgres не відповідає" in caplog.text


@pytest.mark.usefixtures("dead_postgres", "dead_redis")
async def test_both_down_is_503(pg_client: AsyncClient) -> None:
    response = await pg_client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "down", "checks": {"postgres": "down", "redis": "down"}}


@pytest.mark.usefixtures("dead_postgres", "dead_redis")
async def test_response_and_log_do_not_leak_connection_details(
    pg_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    response = await pg_client.get("/health")

    # Лог лише нашого коду: сторонні бібліотеки (coredis) пишуть адресу у свої повідомлення
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("task_tracker_api"))
    assert ours
    for text in (response.text, ours):
        assert "secret-pass" not in text
        assert "127.0.0.1" not in text
        assert "dbname" not in text


async def test_hanging_postgres_is_cut_off_by_timeout(
    pg_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Hanging:
        async def __aenter__(self) -> Hanging:
            await asyncio.sleep(30)
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(db, "SessionLocal", lambda: Hanging())
    monkeypatch.setattr(health, "PROBE_TIMEOUT_SECONDS", 0.05)

    response = await asyncio.wait_for(pg_client.get("/health"), 3)

    assert response.status_code == 503
    assert response.json()["checks"]["postgres"] == "down"


async def test_health_needs_no_token_and_is_not_rate_limited(
    pg_client: AsyncClient, rate_limit_config: RateLimitConfig
) -> None:
    rate_limit_config(default="1/minute", login="1/minute", login_ip="1/minute")

    codes = [(await pg_client.get("/health")).status_code for _ in range(5)]

    assert codes == [200] * 5


async def test_limiter_healthy_is_true_for_memory_and_false_for_dead_redis() -> None:
    assert await RateLimiter("async+memory://").healthy() is True
    assert await RateLimiter(DEAD_REDIS).healthy() is False


async def test_hanging_redis_is_cut_off_by_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    limiter = RateLimiter("async+memory://", timeout=0.05)

    async def hang() -> bool:
        await asyncio.sleep(30)
        return True

    monkeypatch.setattr(limiter._storage, "check", hang)  # pyright: ignore[reportPrivateUsage]
    caplog.set_level(logging.WARNING, logger="task_tracker_api.ratelimit")

    assert await asyncio.wait_for(limiter.healthy(), 2) is False
    assert "TimeoutError" in caplog.text
