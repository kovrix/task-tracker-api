"""Задача send_welcome_email: читає користувача з бази, шле лист, ідемпотентна.

Викликаємо функцію напряму з ctx, який збираємо самі (як це робить arq): без Redis і воркера.
Справжнього воркера на справжній черзі перевіряє test_worker_arq.py.
"""

import logging
from typing import Any

import pytest
from arq import Retry
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from task_tracker_api import db, worker
from task_tracker_api.db import UserRow
from task_tracker_api.jobs import SEND_WELCOME_EMAIL
from task_tracker_api.mail import FakeMailClient, TemporaryMailError
from task_tracker_api.settings import get_settings
from task_tracker_api.user_repository import PostgresUserRepository
from task_tracker_api.worker import MAX_TRIES, send_welcome_email

SessionFactory = async_sessionmaker[AsyncSession]


def make_ctx(factory: SessionFactory, mail: FakeMailClient, job_try: int = 1) -> dict[str, Any]:
    return {"session_factory": factory, "mail": mail, "job_try": job_try}


async def create_user(factory: SessionFactory, email: str = "alice@example.com") -> int:
    async with factory() as session:
        user = await PostgresUserRepository(session).add(email, "hash")
        await session.commit()
    return user.id


async def sent_at(factory: SessionFactory, user_id: int) -> object:
    async with factory() as session:
        return await session.scalar(
            select(UserRow.welcome_email_sent_at).where(UserRow.id == user_id)
        )


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "RETRY_BASE_SECONDS", 2.0)  # відомі значення для перевірок


async def test_sends_mail_and_marks_user(patched_session_local: SessionFactory) -> None:
    user_id = await create_user(patched_session_local)
    mail = FakeMailClient()

    result = await send_welcome_email(make_ctx(patched_session_local, mail), user_id)

    assert result == "sent"
    assert [(m.to, m.idempotency_key) for m in mail.outbox] == [
        ("alice@example.com", f"welcome-email:{user_id}")
    ]
    assert await sent_at(patched_session_local, user_id) is not None


async def test_second_run_sends_nothing(patched_session_local: SessionFactory) -> None:
    """Ідемпотентність: повторний запуск (ретрай, повторна доставка) нового листа не дає."""
    user_id = await create_user(patched_session_local)
    mail = FakeMailClient()
    ctx = make_ctx(patched_session_local, mail)

    first = await send_welcome_email(ctx, user_id)
    second = await send_welcome_email(ctx, user_id)
    third = await send_welcome_email(ctx, user_id)

    assert (first, second, third) == ("sent", "already_sent", "already_sent")
    assert len(mail.outbox) == 1


async def test_mark_timestamp_is_not_overwritten_by_rerun(
    patched_session_local: SessionFactory,
) -> None:
    user_id = await create_user(patched_session_local)
    ctx = make_ctx(patched_session_local, FakeMailClient())
    await send_welcome_email(ctx, user_id)
    first_mark = await sent_at(patched_session_local, user_id)

    await send_welcome_email(ctx, user_id)

    assert await sent_at(patched_session_local, user_id) == first_mark


async def test_each_user_gets_their_own_mail(patched_session_local: SessionFactory) -> None:
    alice = await create_user(patched_session_local, "alice@example.com")
    bob = await create_user(patched_session_local, "bob@example.com")
    mail = FakeMailClient()
    ctx = make_ctx(patched_session_local, mail)

    await send_welcome_email(ctx, alice)
    await send_welcome_email(ctx, bob)

    assert sorted(m.to for m in mail.outbox) == ["alice@example.com", "bob@example.com"]


async def test_missing_user_is_skipped_without_retry(
    patched_session_local: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    mail = FakeMailClient()
    caplog.set_level(logging.WARNING, logger="task_tracker_api.worker")

    result = await send_welcome_email(make_ctx(patched_session_local, mail), 999_999)

    assert result == "user_missing"  # не Retry: користувача видалено, повтор нічого не змінить
    assert mail.outbox == []
    assert "не існує" in caplog.text


async def test_inactive_user_gets_no_mail(patched_session_local: SessionFactory) -> None:
    user_id = await create_user(patched_session_local)
    async with patched_session_local() as session:
        await session.execute(
            text("UPDATE users SET is_active = false WHERE id = :id"), {"id": user_id}
        )
        await session.commit()
    mail = FakeMailClient()

    result = await send_welcome_email(make_ctx(patched_session_local, mail), user_id)

    assert result == "user_inactive"
    assert mail.outbox == []
    assert await sent_at(patched_session_local, user_id) is None


@pytest.mark.parametrize(("job_try", "delay_ms"), [(1, 2000), (2, 4000), (3, 8000), (4, 16000)])
async def test_temporary_error_asks_for_retry_with_growing_delay(
    patched_session_local: SessionFactory, job_try: int, delay_ms: int
) -> None:
    user_id = await create_user(patched_session_local)
    mail = FakeMailClient(fail_first_attempts=99)

    with pytest.raises(Retry) as info:
        await send_welcome_email(make_ctx(patched_session_local, mail, job_try), user_id)

    assert info.value.defer_score == delay_ms
    assert await sent_at(patched_session_local, user_id) is None  # без мітки: повтор дозволено


async def test_retry_delay_is_capped() -> None:
    assert worker.retry_delay(1) == 2
    assert worker.retry_delay(30) == worker.RETRY_MAX_SECONDS


async def test_succeeds_on_a_later_attempt_after_transient_failures(
    patched_session_local: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    user_id = await create_user(patched_session_local)
    mail = FakeMailClient(fail_first_attempts=2)
    caplog.set_level(logging.WARNING, logger="task_tracker_api.worker")

    for job_try in (1, 2):
        with pytest.raises(Retry):
            await send_welcome_email(make_ctx(patched_session_local, mail, job_try), user_id)
    result = await send_welcome_email(make_ctx(patched_session_local, mail, 3), user_id)

    assert result == "sent"
    assert len(mail.outbox) == 1
    assert await sent_at(patched_session_local, user_id) is not None
    assert caplog.text.count("тимчасова помилка") == 2


async def test_gives_up_on_the_last_try_with_the_real_error(
    patched_session_local: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    user_id = await create_user(patched_session_local)
    mail = FakeMailClient(fail_first_attempts=99)
    caplog.set_level(logging.ERROR, logger="task_tracker_api.worker")

    with pytest.raises(TemporaryMailError):  # не Retry: далі пробувати нікому
        await send_welcome_email(make_ctx(patched_session_local, mail, MAX_TRIES), user_id)

    assert "вичерпано" in caplog.text
    assert mail.outbox == []
    assert await sent_at(patched_session_local, user_id) is None


async def test_crash_between_send_and_mark_does_not_send_twice(
    patched_session_local: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Найтонше місце: лист пішов, а воркер упав до запису мітки. Повтор не бачить мітки, тож
    шле знову, але з тим самим idempotency key, і провайдер дублікат ігнорує."""
    user_id = await create_user(patched_session_local)
    mail = FakeMailClient()
    ctx = make_ctx(patched_session_local, mail)
    original = PostgresUserRepository.mark_welcome_email_sent
    calls = 0

    async def crash_once(self: PostgresUserRepository, uid: int) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("воркер упав після відправлення")
        return await original(self, uid)

    monkeypatch.setattr(PostgresUserRepository, "mark_welcome_email_sent", crash_once)

    with pytest.raises(RuntimeError):
        await send_welcome_email(ctx, user_id)
    assert len(mail.outbox) == 1
    assert await sent_at(patched_session_local, user_id) is None  # мітки нема

    result = await send_welcome_email(ctx, user_id)  # повторна доставка задачі

    assert result == "sent"
    assert len(mail.outbox) == 1  # другого листа нема
    assert await sent_at(patched_session_local, user_id) is not None


async def test_no_db_connection_is_held_while_sending(
    patched_session_local: SessionFactory,
) -> None:
    """Сесію закрито до відправлення: повільна пошта не тримає з'єднання з базою."""
    user_id = await create_user(patched_session_local)
    open_sessions: list[int] = []

    class SpyMail(FakeMailClient):
        async def send(self, *, to: str, subject: str, body: str, idempotency_key: str) -> None:
            open_sessions.append(len(sessions_open))
            await super().send(to=to, subject=subject, body=body, idempotency_key=idempotency_key)

    sessions_open: set[int] = set()

    class TrackingFactory:
        def __call__(self) -> AsyncSession:
            session = patched_session_local()
            sessions_open.add(id(session))
            original_close = session.close

            async def close() -> None:
                sessions_open.discard(id(session))
                await original_close()

            session.close = close  # type: ignore[method-assign]
            return session

    ctx: dict[str, Any] = {"session_factory": TrackingFactory(), "mail": SpyMail(), "job_try": 1}

    await send_welcome_email(ctx, user_id)

    assert open_sessions == [0]


async def test_mark_welcome_email_sent_is_atomic_and_once(
    patched_session_local: SessionFactory,
) -> None:
    user_id = await create_user(patched_session_local)
    async with patched_session_local() as session:
        repo = PostgresUserRepository(session)
        assert await repo.mark_welcome_email_sent(user_id) is True
        assert await repo.mark_welcome_email_sent(user_id) is False  # мітку вже поставлено
        assert await repo.mark_welcome_email_sent(999_999) is False  # користувача нема
        assert await repo.mark_welcome_email_sent(2**40) is False  # поза діапазоном id


# --- Налаштування воркера: startup/shutdown і зв'язок з боком API ---


def test_registered_function_name_matches_what_the_api_enqueues() -> None:
    """API ставить задачу за ІМЕНЕМ-рядком: розбіжність дала б «function not found» у воркері."""
    registered = [f.__name__ for f in worker.WorkerSettings.functions if callable(f)]  # type: ignore[union-attr]

    assert registered == [SEND_WELCOME_EMAIL]
    assert worker.WorkerSettings.max_tries == MAX_TRIES


async def test_startup_builds_defaults_and_shutdown_disposes_the_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings().model_copy(update={"mail_fake_failures": 1})
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    disposed: list[bool] = []

    async def fake_dispose(self: AsyncEngine, close: bool = True) -> None:
        disposed.append(True)

    # AsyncEngine має __slots__: підміняємо на класі (нічого справжнього не закриваємо)
    monkeypatch.setattr(AsyncEngine, "dispose", fake_dispose)
    arq_logger = logging.getLogger("arq")
    monkeypatch.setattr(arq_logger, "propagate", True)  # відновиться після тесту
    ctx: dict[str, Any] = {}

    await worker.startup(ctx)

    assert arq_logger.propagate is False  # без дублів рядків arq у консолі воркера

    assert ctx["session_factory"] is db.SessionLocal
    mail: FakeMailClient = ctx["mail"]
    with pytest.raises(TemporaryMailError):  # MAIL_FAKE_FAILURES=1 з налаштувань
        await mail.send(to="a@b.c", subject="s", body="b", idempotency_key="k")
    await worker.shutdown(ctx)
    assert disposed == [True]


async def test_startup_keeps_injected_dependencies_and_does_not_dispose_foreign_engine(
    patched_session_local: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    disposed: list[bool] = []

    async def fake_dispose(self: AsyncEngine, close: bool = True) -> None:
        disposed.append(True)

    # AsyncEngine має __slots__: підміняємо на класі (нічого справжнього не закриваємо)
    monkeypatch.setattr(AsyncEngine, "dispose", fake_dispose)
    mail = FakeMailClient()
    ctx: dict[str, Any] = {"mail": mail, "session_factory": patched_session_local}

    await worker.startup(ctx)
    await worker.shutdown(ctx)

    assert ctx["mail"] is mail
    assert ctx["session_factory"] is patched_session_local
    assert disposed == []  # engine чужий (тестовий), воркер його не закриває
