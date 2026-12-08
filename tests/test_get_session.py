"""get_session: коміт після успіху, відкат і повторний виняток при помилці.

SessionLocal підміняється фабрикою на з'єднанні тестової бази із зовнішньою транзакцією,
яка відкочується в кінці. Тому commit() у get_session лише звільняє SAVEPOINT (в базу
нічого не потрапляє), а різницю між комітом і відкатом усе одно видно.
"""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from task_tracker_api.db import TaskRow, UserRow, get_session


async def add_owner(session: AsyncSession) -> int:
    """tasks.owner_id є FK на users.id, тож задачі потрібен справжній власник."""
    user = UserRow(email="owner@example.com", hashed_password="x")
    session.add(user)
    await session.flush()
    return user.id


async def count_tasks(conn: AsyncConnection) -> int:
    return await conn.scalar(select(func.count()).select_from(TaskRow)) or 0


@pytest.mark.usefixtures("patched_session_local")
async def test_get_session_commits_on_success(connection: AsyncConnection) -> None:
    async with asynccontextmanager(get_session)() as session:
        session.add(TaskRow(title="kept", owner_id=await add_owner(session)))
        await session.flush()

    # Після виходу get_session зробив commit: рядок лишився (звільнений SAVEPOINT)
    assert await count_tasks(connection) == 1


@pytest.mark.usefixtures("patched_session_local")
async def test_get_session_rolls_back_and_reraises_on_error(
    connection: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Без шпигуна тест нічого б не помітив: async with SessionLocal() при виході теж закриває
    # сесію з відкатом, тож рядок зникає і без явного rollback() у get_session.
    rollbacks = 0
    original_rollback = AsyncSession.rollback

    async def spy(self: AsyncSession) -> None:
        nonlocal rollbacks
        rollbacks += 1
        await original_rollback(self)

    monkeypatch.setattr(AsyncSession, "rollback", spy)

    with pytest.raises(RuntimeError, match="boom"):
        async with asynccontextmanager(get_session)() as session:
            session.add(TaskRow(title="discarded", owner_id=await add_owner(session)))
            await session.flush()
            raise RuntimeError("boom")

    assert rollbacks == 1  # явний відкат у гілці except
    assert await count_tasks(connection) == 0  # вставка скасована
