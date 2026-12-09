"""Справжній ланцюжок: TaskQueue → Redis (db 14) → воркер arq → задача → база.

Воркер працює в тому ж процесі й циклі подій (burst: виходить, коли черга порожня), а база
це тестове з'єднання. Тут видно те, чого не видно в unit-тестах задачі: ретраї з відкладенням
через сам arq, дедуплікацію за job id і результат задачі.
"""

import logging
from typing import Any

import pytest
from arq.connections import RedisSettings
from arq.jobs import Job, JobStatus, SerializationError
from arq.worker import Worker, create_worker
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from task_tracker_api import worker
from task_tracker_api.db import UserRow
from task_tracker_api.jobs import TaskQueue, create_queue_pool, queue_job, welcome_email_job_id
from task_tracker_api.mail import FakeMailClient
from task_tracker_api.user_repository import PostgresUserRepository
from task_tracker_api.worker import MAX_TRIES, WorkerSettings

SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def instant_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "RETRY_BASE_SECONDS", 0.01)


async def create_user(factory: SessionFactory) -> int:
    async with factory() as session:
        user = await PostgresUserRepository(session).add("alice@example.com", "hash")
        await session.commit()
    return user.id


def make_worker(url: str, factory: SessionFactory, mail: FakeMailClient) -> Worker:
    return create_worker(
        WorkerSettings,
        redis_settings=RedisSettings.from_dsn(url),
        ctx={"mail": mail, "session_factory": factory},
        burst=True,
        handle_signals=False,
        poll_delay=0.01,
    )


async def run_to_completion(w: Worker) -> None:
    try:
        await w.main()
    finally:
        await w.close()


async def job_of(url: str, user_id: int) -> tuple[Job, Any]:
    pool = await create_queue_pool(RedisSettings.from_dsn(url))
    return queue_job(pool, welcome_email_job_id(user_id)), pool


async def marked(factory: SessionFactory, user_id: int) -> bool:
    async with factory() as session:
        value = await session.scalar(
            select(UserRow.welcome_email_sent_at).where(UserRow.id == user_id)
        )
    return value is not None


async def test_enqueued_job_is_executed_by_the_worker(
    queue_redis_url: str, patched_session_local: SessionFactory
) -> None:
    user_id = await create_user(patched_session_local)
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))
    await queue.enqueue_welcome_email(user_id)
    await queue.close()
    mail = FakeMailClient()

    await run_to_completion(make_worker(queue_redis_url, patched_session_local, mail))

    job, pool = await job_of(queue_redis_url, user_id)
    try:
        assert await job.result(timeout=5) == "sent"
        assert await job.status() is JobStatus.complete
    finally:
        await pool.aclose()
    assert [m.to for m in mail.outbox] == ["alice@example.com"]
    assert await marked(patched_session_local, user_id)


async def test_transient_failures_are_retried_by_arq_until_success(
    queue_redis_url: str, patched_session_local: SessionFactory
) -> None:
    user_id = await create_user(patched_session_local)
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))
    await queue.enqueue_welcome_email(user_id)
    await queue.close()
    mail = FakeMailClient(fail_first_attempts=2)

    await run_to_completion(make_worker(queue_redis_url, patched_session_local, mail))

    job, pool = await job_of(queue_redis_url, user_id)
    try:
        assert await job.result(timeout=5) == "sent"
        info = await job.result_info()
        assert info is not None
        assert info.job_try == 3  # дві невдачі й успіх на третій спробі
    finally:
        await pool.aclose()
    assert len(mail.outbox) == 1
    assert await marked(patched_session_local, user_id)


async def test_job_that_keeps_failing_ends_as_failed_without_mark(
    queue_redis_url: str,
    patched_session_local: SessionFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user_id = await create_user(patched_session_local)
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))
    await queue.enqueue_welcome_email(user_id)
    await queue.close()
    mail = FakeMailClient(fail_first_attempts=10_000)
    caplog.set_level(logging.WARNING, logger="task_tracker_api.worker")

    await run_to_completion(make_worker(queue_redis_url, patched_session_local, mail))

    job, pool = await job_of(queue_redis_url, user_id)
    try:
        # JSON не вміє виняток: серіалізатор кладе його рядком «Тип: текст», а arq піднімає
        # SerializationError із цим текстом (з pickle прийшов би сам TemporaryMailError)
        with pytest.raises(SerializationError, match="TemporaryMailError"):
            await job.result(timeout=5)
        info = await job.result_info()
        assert info is not None
        assert info.job_try == MAX_TRIES
        assert info.success is False
    finally:
        await pool.aclose()
    assert mail.outbox == []
    assert not await marked(patched_session_local, user_id)
    assert caplog.text.count("тимчасова помилка") == MAX_TRIES - 1
    assert "вичерпано" in caplog.text


async def test_duplicate_enqueue_sends_one_mail(
    queue_redis_url: str, patched_session_local: SessionFactory
) -> None:
    user_id = await create_user(patched_session_local)
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))
    for _ in range(3):
        await queue.enqueue_welcome_email(user_id)
    await queue.close()
    mail = FakeMailClient()

    await run_to_completion(make_worker(queue_redis_url, patched_session_local, mail))

    assert len(mail.outbox) == 1


async def test_job_for_a_deleted_user_completes_quietly(
    queue_redis_url: str, patched_session_local: SessionFactory
) -> None:
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))
    await queue.enqueue_welcome_email(424_242)  # такого користувача немає
    await queue.close()
    mail = FakeMailClient()

    await run_to_completion(make_worker(queue_redis_url, patched_session_local, mail))

    job, pool = await job_of(queue_redis_url, 424_242)
    try:
        assert await job.result(timeout=5) == "user_missing"
    finally:
        await pool.aclose()
    assert mail.outbox == []
