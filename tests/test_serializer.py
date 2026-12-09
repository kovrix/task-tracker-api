"""JSON замість pickle в черзі arq: формат, обробка винятків і головне, безпека.

Навіщо: pickle.loads виконує код із даних. Хто може записати в Redis, той виконує код на
воркері. Тут це показано напряму: підкладений pickle-пейлоад воркер не виконує.
"""

import builtins
import json
import pickle
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from arq.connections import RedisSettings
from arq.jobs import SerializationError
from arq.worker import Worker, create_worker
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from task_tracker_api import jobs
from task_tracker_api.jobs import (
    TaskQueue,
    create_queue_pool,
    deserialize_job,
    queue_job,
    serialize_job,
    welcome_email_job_id,
)
from task_tracker_api.mail import FakeMailClient
from task_tracker_api.worker import WorkerSettings

MARKER = "PWNED_BY_PICKLE"
SessionFactory = async_sessionmaker[AsyncSession]


class Evil:
    """Класичний шкідливий pickle: при розпакуванні виконує довільний код (тут нешкідливий:
    лише виставляє позначку в builtins)."""

    def __reduce__(self) -> tuple[Any, tuple[str]]:
        return (exec, (f"import builtins; builtins.{MARKER} = True",))


@pytest.fixture(autouse=True)
def clean_marker() -> Iterator[None]:
    yield
    if hasattr(builtins, MARKER):
        delattr(builtins, MARKER)


# --- Формат ---


def test_roundtrip_and_output_is_plain_json() -> None:
    data: dict[str, Any] = {
        "t": 1,
        "f": "send_welcome_email",
        "a": [7],
        "k": {},
        "et": 1234567890123,
    }

    raw = serialize_job(data)

    assert json.loads(raw) == data  # звичайний JSON: його читає будь-який інструмент
    assert raw.startswith(b"{")  # не pickle (той починається з \x80)
    assert deserialize_job(raw) == data


def test_tuple_args_come_back_as_a_list() -> None:
    """arq кладе аргументи кортежем, а JSON знає лише списки: це нормально для ('a',)."""
    assert deserialize_job(serialize_job({"a": (7,)})) == {"a": [7]}


def test_exception_in_a_result_becomes_a_readable_string() -> None:
    raw = serialize_job({"s": False, "r": ValueError("boom")})

    assert deserialize_job(raw)["r"] == "ValueError: boom"


def test_only_plain_data_is_allowed_in_jobs() -> None:
    with pytest.raises(TypeError, match="datetime"):
        serialize_job({"a": [datetime.now(UTC)]})
    with pytest.raises(TypeError, match="set"):
        serialize_job({"a": [{1, 2}]})


def test_worker_and_api_use_the_same_serializer() -> None:
    assert WorkerSettings.job_serializer is jobs.serialize_job
    assert WorkerSettings.job_deserializer is jobs.deserialize_job


# --- У справжньому Redis ---


async def test_job_and_result_in_redis_are_json(
    queue_redis_url: str, committing_session_factory: SessionFactory
) -> None:
    from task_tracker_api.user_repository import PostgresUserRepository

    async with committing_session_factory() as session:
        user = await PostgresUserRepository(session).add("a@example.com", "hash")
        await session.commit()
    settings = RedisSettings.from_dsn(queue_redis_url)
    queue = TaskQueue(settings)
    await queue.enqueue_welcome_email(user.id)
    await queue.close()
    pool = await create_queue_pool(settings)
    try:
        job_key = f"arq:job:{welcome_email_job_id(user.id)}"
        queued = json.loads(await cast("Any", pool).get(job_key))
        assert (queued["f"], queued["a"], queued["k"]) == ("send_welcome_email", [user.id], {})

        w = make_worker(queue_redis_url, committing_session_factory)
        await run_burst(w)

        result_key = f"arq:result:{welcome_email_job_id(user.id)}"
        stored = json.loads(await cast("Any", pool).get(result_key))
        assert (stored["s"], stored["r"]) == (True, "sent")
    finally:
        await pool.aclose()


def make_worker(url: str, factory: SessionFactory) -> Worker:
    return create_worker(
        WorkerSettings,
        redis_settings=RedisSettings.from_dsn(url),
        ctx={"mail": FakeMailClient(), "session_factory": factory},
        burst=True,
        handle_signals=False,
        poll_delay=0.01,
    )


async def run_burst(w: Worker) -> None:
    try:
        await w.main()
    finally:
        await w.close()


# --- Навіщо це все: безпека ---


def test_control_pickle_would_execute_the_payload() -> None:
    """Контроль: стандартний pickle виконує код із даних. Саме це вмикав типовий arq."""
    pickle.loads(pickle.dumps(Evil()))

    assert getattr(builtins, MARKER, False) is True


async def test_planted_pickle_payload_is_not_executed_by_the_worker(
    queue_redis_url: str, committing_session_factory: SessionFactory
) -> None:
    """Зловмисник із доступом до Redis підміняє задачу pickle-пейлоадом. Воркер із JSON його
    не виконує: це помилка розбору, а не виконання коду."""
    settings = RedisSettings.from_dsn(queue_redis_url)
    queue = TaskQueue(settings)
    await queue.enqueue_welcome_email(77)
    await queue.close()
    job_id = welcome_email_job_id(77)
    pool = await create_queue_pool(settings)
    try:
        await cast("Any", pool).set(f"arq:job:{job_id}", pickle.dumps(Evil()))

        await run_burst(make_worker(queue_redis_url, committing_session_factory))

        assert not hasattr(builtins, MARKER)  # код не виконано
        with pytest.raises(SerializationError):  # задача відхилена як невалідна
            await queue_job(pool, job_id).result(timeout=5)
    finally:
        await pool.aclose()
