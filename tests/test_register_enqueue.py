"""Реєстрація ставить вітальний лист у чергу: після коміту, лише для нових, без впливу на 201."""

import logging

import pytest
from arq.connections import RedisSettings
from conftest import RecordingQueue
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from task_tracker_api.api import app
from task_tracker_api.jobs import TaskQueue, get_task_queue

PASSWORD = "correct horse battery"


async def register(client: AsyncClient, email: str, password: str = PASSWORD) -> int:
    return (await client.post("/users", json={"email": email, "password": password})).status_code


async def test_registration_enqueues_welcome_email_for_the_new_user(
    pg_client: AsyncClient, task_queue: RecordingQueue
) -> None:
    response = await pg_client.post("/users", json={"email": "a@example.com", "password": PASSWORD})

    assert response.status_code == 201
    assert task_queue.enqueued == [response.json()["id"]]
    assert "welcome" not in response.text  # у відповідь API внутрішнє поле не потрапляє


async def test_each_registration_enqueues_its_own_user(
    pg_client: AsyncClient, task_queue: RecordingQueue
) -> None:
    ids: list[int] = []
    for email in ("a@example.com", "b@example.com"):
        r = await pg_client.post("/users", json={"email": email, "password": PASSWORD})
        ids.append(r.json()["id"])

    assert task_queue.enqueued == ids


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"email": "dup@example.com", "password": PASSWORD}, 409),  # дублікат (після першого)
        ({"email": "not-an-email", "password": PASSWORD}, 422),
        ({"email": "x@example.com", "password": "short"}, 422),
    ],
)
async def test_failed_registration_enqueues_nothing(
    pg_client: AsyncClient, task_queue: RecordingQueue, payload: dict[str, str], status: int
) -> None:
    await register(pg_client, "dup@example.com")
    task_queue.enqueued.clear()

    response = await pg_client.post("/users", json=payload)

    assert response.status_code == status
    assert task_queue.enqueued == []


async def test_enqueue_happens_after_the_commit(
    pg_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Задача, поставлена до коміту, могла б дійти до воркера раніше за користувача в базі."""
    events: list[str] = []
    original_commit = AsyncSession.commit

    async def traced_commit(self: AsyncSession) -> None:
        events.append("commit")
        await original_commit(self)

    class TracingQueue(RecordingQueue):
        async def enqueue_welcome_email(self, user_id: int) -> None:
            events.append("enqueue")
            await super().enqueue_welcome_email(user_id)

    monkeypatch.setattr(AsyncSession, "commit", traced_commit)
    queue = TracingQueue()
    app.dependency_overrides[get_task_queue] = lambda: queue

    assert await register(pg_client, "a@example.com") == 201

    assert events == ["commit", "enqueue"]


async def test_dead_queue_does_not_break_registration(
    pg_client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    dead = TaskQueue(RedisSettings.from_dsn("redis://127.0.0.1:1/1"))
    app.dependency_overrides[get_task_queue] = lambda: dead
    caplog.set_level(logging.ERROR, logger="task_tracker_api.jobs")

    response = await pg_client.post("/users", json={"email": "a@example.com", "password": PASSWORD})

    assert response.status_code == 201  # користувач збережено, лист лише втрачено
    assert "Не вдалося поставити" in caplog.text
    login = await pg_client.post(
        "/auth/token", data={"username": "a@example.com", "password": PASSWORD}
    )
    assert login.status_code == 200
