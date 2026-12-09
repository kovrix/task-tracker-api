"""Недоступне сховище лічильників (Redis): fail-closed для логіну/реєстрації, fail-open для решти.

«Недоступний Redis» це справжній URI на порт, де ніхто не слухає: помилку з'єднання кидає
сама бібліотека, а не підмінений об'єкт. Токени готуємо ДО підміни обмежувача.
"""

import asyncio
import logging
from collections.abc import Callable, Iterator

import pytest
from conftest import AuthHeaders
from httpx import AsyncClient
from limits import parse
from limits.errors import StorageError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from task_tracker_api.api import app
from task_tracker_api.deps import get_rate_limiter
from task_tracker_api.errors import RateLimitedError, RateLimiterUnavailableError
from task_tracker_api.ratelimit import RateLimiter
from task_tracker_api.routers import auth as auth_router
from task_tracker_api.routers import users as users_router

DEAD_REDIS = "async+redis://127.0.0.1:1/0"
LOGGER = "task_tracker_api.ratelimit"
PASSWORD = "correct horse battery"


@pytest.fixture
def dead_redis() -> Iterator[None]:
    app.dependency_overrides[get_rate_limiter] = lambda: RateLimiter(DEAD_REDIS)
    yield
    app.dependency_overrides.pop(get_rate_limiter, None)


def storage_errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.ERROR]


# --- Ендпоінти ---


async def test_login_fails_closed_when_storage_is_down(
    pg_client: AsyncClient,
    auth_headers: AuthHeaders,
    dead_redis: None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del dead_redis
    verified: list[str] = []
    original = auth_router.verify_or_dummy

    async def spy(plain: str, hashed: str | None) -> bool:
        verified.append(plain)
        return await original(plain, hashed)

    monkeypatch.setattr(auth_router, "verify_or_dummy", spy)
    caplog.set_level(logging.ERROR, logger=LOGGER)

    # Навіть із правильним паролем: без працюючого ліміту вхід закритий
    response = await pg_client.post(
        "/auth/token", data={"username": "nobody@example.com", "password": PASSWORD}
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "Service temporarily unavailable"}
    assert verified == []  # до перевірки пароля (Argon2) не дійшло
    [record] = storage_errors(caplog)[:1]
    assert "fail-closed" in record.getMessage()
    assert "ConnectionError" in record.getMessage()


async def test_register_fails_closed_and_does_not_create_user(
    pg_client: AsyncClient,
    dead_redis: None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del dead_redis
    hashed: list[str] = []
    original = users_router.hash_password

    async def spy(plain: str) -> str:
        hashed.append(plain)
        return await original(plain)

    monkeypatch.setattr(users_router, "hash_password", spy)
    caplog.set_level(logging.ERROR, logger=LOGGER)

    response = await pg_client.post(
        "/users", json={"email": "new@example.com", "password": PASSWORD}
    )

    assert response.status_code == 503
    assert hashed == []  # не хешували й не писали в базу
    assert "fail-closed" in storage_errors(caplog)[0].getMessage()


async def test_protected_routes_fail_open_when_storage_is_down(
    pg_client: AsyncClient,
    auth_headers: AuthHeaders,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alice = await auth_headers("alice@example.com")
    app.dependency_overrides[get_rate_limiter] = lambda: RateLimiter(DEAD_REDIS)
    caplog.set_level(logging.ERROR, logger=LOGGER)
    try:
        created = await pg_client.post("/tasks", json={"title": "t"}, headers=alice)
        listed = await pg_client.get("/tasks", headers=alice)
        me = await pg_client.get("/users/me", headers=alice)
    finally:
        app.dependency_overrides.pop(get_rate_limiter, None)

    assert created.status_code == 201
    assert listed.status_code == 200
    assert [t["title"] for t in listed.json()] == ["t"]
    assert me.status_code == 200
    # Кожен пропущений запит лишає запис у лозі: збій не лишається непоміченим
    records = storage_errors(caplog)
    assert len(records) == 3
    assert all("fail-open" in r.getMessage() for r in records)


async def test_unauthenticated_request_is_still_401_when_storage_is_down(
    pg_client: AsyncClient, dead_redis: None
) -> None:
    del dead_redis
    # Недійсний токен відхиляється до звернення до сховища: 401, а не 503
    response = await pg_client.get("/tasks", headers={"Authorization": "Bearer junk"})
    assert response.status_code == 401


async def test_log_does_not_leak_ip_or_email(
    client_from: Callable[[str], AsyncClient],
    dead_redis: None,
    caplog: pytest.LogCaptureFixture,
    patched_session_local: async_sessionmaker[AsyncSession],
) -> None:
    del dead_redis
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    async with client_from("203.0.113.77") as client:
        await client.post(
            "/auth/token", data={"username": "secret.person@example.com", "password": PASSWORD}
        )

    text = " ".join(r.getMessage() for r in caplog.records if r.name == LOGGER)
    assert text
    assert "203.0.113.77" not in text
    assert "secret.person" not in text


# --- Сам обмежувач ---


async def test_closed_by_default_and_open_on_request() -> None:
    limiter = RateLimiter(DEAD_REDIS)
    limit = parse("5/minute")

    with pytest.raises(RateLimiterUnavailableError):
        await limiter.hit(limit, "k")
    await limiter.hit(limit, "k", fail_open=True)  # не кидає


async def test_hanging_storage_is_cut_off_by_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Redis не відмовляє, а мовчить: без власного таймауту запит завис би."""
    limiter = RateLimiter("async+memory://", timeout=0.05)

    async def hang(*_: object, **__: object) -> bool:
        await asyncio.sleep(30)
        return True

    monkeypatch.setattr(limiter._strategy, "hit", hang)  # pyright: ignore[reportPrivateUsage]
    caplog.set_level(logging.ERROR, logger=LOGGER)
    limit = parse("5/minute")

    with pytest.raises(RateLimiterUnavailableError):
        await asyncio.wait_for(limiter.hit(limit, "k"), 2)
    await asyncio.wait_for(limiter.hit(limit, "k", fail_open=True), 2)
    assert "TimeoutError" in storage_errors(caplog)[0].getMessage()


async def test_storage_failure_while_computing_retry_after_still_gives_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ліміт уже перевищено: збій на кроці Retry-After не повинен ні пропустити, ні дати 503."""
    limiter = RateLimiter("async+memory://")
    limit = parse("1/minute")
    await limiter.hit(limit, "k")

    async def broken(*_: object, **__: object) -> object:
        raise StorageError(ConnectionError("down"))

    monkeypatch.setattr(limiter._strategy, "get_window_stats", broken)  # pyright: ignore[reportPrivateUsage]

    for fail_open in (False, True):
        with pytest.raises(RateLimitedError) as info:
            await limiter.hit(limit, "k", fail_open=fail_open)
        assert info.value.retry_after == 60  # повне вікно: безпечна верхня оцінка
