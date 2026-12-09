"""Постановка задач: TaskQueue не ламає реєстрацію, дедуплікує, не висить на мертвому Redis."""

import asyncio
import logging
import time
from typing import Any, cast

import pytest
from arq.connections import RedisSettings

from task_tracker_api import jobs
from task_tracker_api.jobs import TaskQueue, create_queue_pool, welcome_email_job_id

DEAD_REDIS = "redis://127.0.0.1:1/1"


def dead_settings() -> RedisSettings:
    return RedisSettings.from_dsn(DEAD_REDIS)


LOGGER = "task_tracker_api.jobs"


def test_job_id_is_stable_per_user() -> None:
    assert welcome_email_job_id(7) == "welcome-email:7"
    assert welcome_email_job_id(7) != welcome_email_job_id(8)


async def test_dead_redis_does_not_raise_and_is_logged_fast(
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue = TaskQueue(dead_settings())
    caplog.set_level(logging.ERROR, logger=LOGGER)

    started = time.monotonic()
    await queue.enqueue_welcome_email(1)
    await queue.enqueue_welcome_email(2)  # пул скинуто, друга спроба знову пробує й теж не падає
    elapsed = time.monotonic() - started

    assert caplog.text.count("Не вдалося поставити") == 2
    assert "user_id=1" in caplog.text
    assert "ConnectionError" in caplog.text
    assert elapsed < 2  # без 5 повторів по секунді, які arq робить за замовчуванням


async def test_hanging_redis_is_cut_off_by_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def hang(*_: object, **__: object) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(jobs, "create_pool", hang)
    caplog.set_level(logging.ERROR, logger=LOGGER)

    await asyncio.wait_for(TaskQueue(dead_settings(), timeout=0.05).enqueue_welcome_email(1), 2)

    assert "TimeoutError" in caplog.text


async def test_log_does_not_contain_connection_details(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    await TaskQueue(
        RedisSettings.from_dsn("redis://user:s3cret@127.0.0.1:1/1")
    ).enqueue_welcome_email(1)

    ours = " ".join(r.getMessage() for r in caplog.records if r.name == LOGGER)
    assert ours
    assert "s3cret" not in ours
    assert "127.0.0.1" not in ours


async def test_enqueues_with_deterministic_id_and_deduplicates(
    queue_redis_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))
    caplog.set_level(logging.INFO, logger=LOGGER)

    await queue.enqueue_welcome_email(7)
    await queue.enqueue_welcome_email(7)  # те саме id: вдруге в чергу не потрапляє
    await queue.enqueue_welcome_email(8)
    await queue.close()

    pool = await create_queue_pool(RedisSettings.from_dsn(queue_redis_url))
    try:
        raw = cast("list[bytes]", await cast("Any", pool).zrange("arq:queue", 0, -1))
        queued = sorted(job_id.decode() for job_id in raw)
    finally:
        await pool.aclose()
    assert queued == ["welcome-email:7", "welcome-email:8"]
    assert "уже в черзі" in caplog.text


async def test_close_is_idempotent_and_queue_reconnects(queue_redis_url: str) -> None:
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))

    await queue.close()  # нічого не відкривали
    await queue.enqueue_welcome_email(1)
    await queue.close()
    await queue.close()
    await queue.enqueue_welcome_email(2)  # після закриття з'єднання відкривається знову
    await queue.close()


async def test_connect_on_dead_redis_does_not_raise_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    queue = TaskQueue(dead_settings())
    caplog.set_level(logging.WARNING, logger=LOGGER)

    await queue.connect()  # застосунок має стартувати й без Redis

    assert "недоступна на старті" in caplog.text
    assert "ConnectionError" in caplog.text


async def test_connect_opens_the_pool_and_enqueue_reuses_it(
    queue_redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[object] = []
    original = jobs.create_pool

    async def counting_create_pool(*args: Any, **kwargs: Any) -> Any:
        pool = await original(*args, **kwargs)
        created.append(pool)
        return pool

    monkeypatch.setattr(jobs, "create_pool", counting_create_pool)
    queue = TaskQueue(RedisSettings.from_dsn(queue_redis_url))

    await queue.connect()
    await queue.connect()
    await queue.enqueue_welcome_email(1)
    await queue.enqueue_welcome_email(2)
    await queue.close()

    assert len(created) == 1  # один пул на все: з'єднання відкрито на старті, а не на запит


async def test_does_not_mutate_the_settings_it_was_given() -> None:
    """Воркер бере ті самі налаштування, і йому повтори з'єднання потрібні (за замовчуванням 5)."""
    given = RedisSettings.from_dsn(DEAD_REDIS)

    TaskQueue(given)

    assert given.conn_retries == 5
