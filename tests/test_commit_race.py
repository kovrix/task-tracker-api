"""Гонка з комітом: воркер не повинен отримати задачу раніше, ніж користувач зафіксований.

Усе на справжніх транзакціях: сесії на окремих з'єднаннях зі справжніми комітами, справжня
черга (Redis db 14), справжній воркер arq, що працює ПАРАЛЕЛЬНО із запитом і опитує чергу
кожні 10 мс. Коміт навмисно сповільнено, щоб вікно гонки було широким і тест не залежав
від везіння.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
from arq.connections import RedisSettings
from arq.worker import Worker, create_worker
from conftest import RecordingQueue
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from task_tracker_api import api
from task_tracker_api.api import app
from task_tracker_api.db import UserRow
from task_tracker_api.jobs import (
    TaskQueue,
    create_queue_pool,
    get_task_queue,
    queue_job,
    welcome_email_job_id,
)
from task_tracker_api.mail import FakeMailClient
from task_tracker_api.settings import get_settings
from task_tracker_api.user_repository import PostgresUserRepository
from task_tracker_api.worker import WorkerSettings

PASSWORD = "correct horse battery"
EMAIL = "race@example.com"
COMMIT_DELAY = 0.4  # скільки триває «повільний» коміт: у цьому вікні воркер уже опитує чергу

SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture
def slow_first_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Перший коміт триває COMMIT_DELAY секунд (реєстрація); решта (мітка воркера) швидкі."""
    original = AsyncSession.commit
    calls = 0

    async def slow(self: AsyncSession) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(COMMIT_DELAY)
        await original(self)

    monkeypatch.setattr(AsyncSession, "commit", slow)


@pytest_asyncio.fixture
async def running_worker(
    queue_redis_url: str, committing_session_factory: SessionFactory
) -> AsyncIterator[FakeMailClient]:
    """Справжній воркер arq у фоні (не burst): опитує чергу, поки йде тест."""
    mail = FakeMailClient()
    worker: Worker = create_worker(
        WorkerSettings,
        redis_settings=RedisSettings.from_dsn(queue_redis_url),
        ctx={"mail": mail, "session_factory": committing_session_factory},
        handle_signals=False,
        poll_delay=0.01,
    )
    task = asyncio.create_task(worker.main())
    try:
        yield mail
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await worker.close()


async def job_result(queue_redis_url: str, user_id: int) -> Any:
    pool = await create_queue_pool(RedisSettings.from_dsn(queue_redis_url))
    try:
        return await queue_job(pool, welcome_email_job_id(user_id)).result(timeout=5)
    finally:
        await pool.aclose()


def use_queue_url(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    settings = get_settings().model_copy(update={"queue_redis_url": url})
    monkeypatch.setattr(api, "get_settings", lambda: settings)


@pytest.fixture
def real_queue() -> Iterator[None]:
    app.dependency_overrides.pop(get_task_queue, None)
    yield


@pytest.mark.usefixtures("real_queue", "slow_first_commit")
async def test_worker_sees_a_user_registered_through_the_api(
    queue_redis_url: str,
    committing_session_factory: SessionFactory,
    running_worker: FakeMailClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Доказ: поки реєстрація коммітиться (0,4 с), воркер уже опитує чергу, і все одно знаходить
    користувача, бо задача з'являється в черзі лише ПІСЛЯ коміту."""
    use_queue_url(monkeypatch, queue_redis_url)
    transport = ASGITransport(app=app)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            started = time.monotonic()
            response = await client.post("/users", json={"email": EMAIL, "password": PASSWORD})
            elapsed = time.monotonic() - started
        user_id = response.json()["id"]

        result = await job_result(queue_redis_url, user_id)

    assert response.status_code == 201
    assert elapsed >= COMMIT_DELAY  # сценарій справді виконувся: коміт був повільним
    assert result == "sent"  # воркер знайшов користувача, а не «user_missing»
    assert [m.to for m in running_worker.outbox] == [EMAIL]
    async with committing_session_factory() as session:
        assert await session.scalar(
            select(UserRow.welcome_email_sent_at).where(UserRow.id == user_id)
        )


@pytest.mark.usefixtures("running_worker")
async def test_enqueue_before_commit_would_be_invisible_to_the_worker(
    queue_redis_url: str, committing_session_factory: SessionFactory
) -> None:
    """Контрольний тест: показує, ЩО саме ламається при постановці до коміту (і чому її немає
    в ендпоінті). Те саме ставлення, але до COMMIT: воркер відповідає «user_missing»."""
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))
    async with committing_session_factory() as session:
        user = await PostgresUserRepository(session).add(EMAIL, "hash")  # INSERT без COMMIT
        await queue.enqueue_welcome_email(user.id)  # задача пішла, користувач ще невидимий

        result = await job_result(queue_redis_url, user.id)

        await session.commit()
    await queue.close()

    assert result == "user_missing"  # саме ця гонка, від якої захищає «після коміту»


async def test_failed_commit_leaves_nothing_in_the_queue(
    committing_session_factory: SessionFactory,
    task_queue: RecordingQueue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Зворотний бік: якщо коміт не вдався, задачі в черзі нема (немає «листа неіснуючому»)."""

    async def failing_commit(self: AsyncSession) -> None:
        raise RuntimeError("коміт не вдався")

    monkeypatch.setattr(AsyncSession, "commit", failing_commit)
    transport = ASGITransport(app=app, raise_app_exceptions=False)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/users", json={"email": EMAIL, "password": PASSWORD})

    assert response.status_code == 500
    assert task_queue.enqueued == []
    async with committing_session_factory() as session:
        assert await session.scalar(select(UserRow).where(UserRow.email == EMAIL)) is None
