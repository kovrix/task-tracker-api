"""Пул черги в lifespan: відкривається на старті, віддається залежністю, закривається на зупинці.
Адреса Redis одна на API й воркера: береться з Settings."""

import logging
from collections.abc import Iterator
from typing import Any, cast

import pytest
from arq.connections import RedisSettings
from httpx import AsyncClient

from task_tracker_api import api, worker
from task_tracker_api.api import app
from task_tracker_api.jobs import TaskQueue, create_queue_pool, get_task_queue
from task_tracker_api.settings import get_settings

PASSWORD = "correct horse battery"


@pytest.fixture
def real_queue() -> Iterator[None]:
    """Знімає підміну черги з conftest: потрібна справжня, створена lifespan."""
    app.dependency_overrides.pop(get_task_queue, None)
    yield


def use_queue_url(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    settings = get_settings().model_copy(update={"queue_redis_url": url})
    monkeypatch.setattr(api, "get_settings", lambda: settings)


def pool_of(queue: TaskQueue) -> object:
    return queue._pool  # pyright: ignore[reportPrivateUsage]


async def test_startup_opens_pool_and_shutdown_closes_it(
    queue_redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_queue_url(monkeypatch, queue_redis_url)

    async with app.router.lifespan_context(app):
        queue: TaskQueue = app.state.task_queue
        assert pool_of(queue) is not None  # з'єднання відкрито на старті, а не на першому запиті

    assert pool_of(queue) is None  # закрито при зупинці


async def test_shutdown_closes_the_queue_even_if_the_app_failed(
    queue_redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_queue_url(monkeypatch, queue_redis_url)
    queue: TaskQueue | None = None

    with pytest.raises(RuntimeError, match="boom"):
        async with app.router.lifespan_context(app):
            queue = app.state.task_queue
            raise RuntimeError("boom")

    assert queue is not None

    assert pool_of(queue) is None


async def test_app_starts_when_redis_is_down(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    use_queue_url(monkeypatch, "redis://127.0.0.1:1/1")
    caplog.set_level(logging.WARNING, logger="task_tracker_api.jobs")

    async with app.router.lifespan_context(app):  # не кидає
        assert isinstance(app.state.task_queue, TaskQueue)

    assert "недоступна на старті" in caplog.text


@pytest.mark.usefixtures("real_queue")
async def test_registration_enqueues_through_the_lifespan_pool(
    pg_client: AsyncClient, queue_redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_queue_url(monkeypatch, queue_redis_url)

    async with app.router.lifespan_context(app):
        response = await pg_client.post(
            "/users", json={"email": "a@example.com", "password": PASSWORD}
        )
        assert response.status_code == 201
        user_id = response.json()["id"]

    pool = await create_queue_pool(RedisSettings.from_dsn(queue_redis_url))
    try:
        queued = cast("list[bytes]", await cast("Any", pool).zrange("arq:queue", 0, -1))
    finally:
        await pool.aclose()
    assert [job.decode() for job in queued] == [f"welcome-email:{user_id}"]


async def test_dependency_returns_the_queue_from_app_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_queue_url(monkeypatch, "redis://127.0.0.1:1/1")

    async with app.router.lifespan_context(app):

        class FakeRequest:
            app = app

        assert get_task_queue(cast("Any", FakeRequest())) is app.state.task_queue


# --- Одне джерело налаштувань Redis для API і воркера ---


def test_settings_build_arq_redis_settings_from_the_single_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(
        update={"queue_redis_url": "redis://user:pw@redis.internal:6380/3"}
    )

    redis = settings.queue_redis_settings()

    assert (redis.host, redis.port, redis.database) == ("redis.internal", 6380, 3)
    assert (redis.username, redis.password) == ("user", "pw")
    assert settings.queue_redis_settings() is not redis  # щоразу новий об'єкт


def test_worker_uses_the_same_settings_as_the_api() -> None:
    expected = get_settings().queue_redis_settings()

    actual = worker.WorkerSettings.redis_settings

    assert (actual.host, actual.port, actual.database) == (
        expected.host,
        expected.port,
        expected.database,
    )
    assert actual.conn_retries == 5  # воркеру повтори з'єднання потрібні, API ні


def test_api_and_worker_do_not_parse_the_dsn_themselves() -> None:
    """Єдиний розбір адреси: Settings. В інших модулях RedisSettings.from_dsn не викликають."""
    from pathlib import Path

    src = Path(api.__file__).parent
    offenders = [
        path.name
        for path in src.glob("*.py")
        if "from_dsn(" in path.read_text() and path.name != "settings.py"
    ]

    assert offenders == []
