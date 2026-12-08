"""Перевірка самих фікстур test_engine і db_session."""

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from task_tracker_api.db import Project, TaskRow, UserRow


async def test_schema_comes_from_migrations(test_engine: AsyncEngine) -> None:
    async with test_engine.connect() as conn:
        version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        index = await conn.scalar(
            text("SELECT indexname FROM pg_indexes WHERE indexname = 'ix_tasks_project_id'")
        )
    assert version is not None
    assert index == "ix_tasks_project_id"


async def test_commit_is_not_visible_outside(
    db_session: AsyncSession, test_engine: AsyncEngine
) -> None:
    owner = UserRow(email="owner@example.com", hashed_password="x")
    db_session.add(owner)
    await db_session.flush()
    db_session.add(Project(name="p", tasks=[TaskRow(title="t", owner_id=owner.id)]))
    await db_session.commit()  # лише SAVEPOINT, не справжній COMMIT

    assert await db_session.scalar(select(func.count()).select_from(Project)) == 1
    async with test_engine.connect() as other:  # інше з'єднання нічого не бачить
        assert await other.scalar(select(func.count()).select_from(Project)) == 0


async def test_rollback_leaves_table_empty(test_engine: AsyncEngine) -> None:
    """Один тест програє весь цикл db_session, тож не залежить від порядку запуску.

    Кроки ті самі, що у фікстурі db_session: зовнішня транзакція, сесія з SAVEPOINT,
    commit() у коді, rollback зовнішньої. Якщо змінюєте фікстуру, змініть і тут.
    """
    async with test_engine.connect() as connection:
        outer = await connection.begin()
        session = AsyncSession(bind=connection, join_transaction_mode="create_savepoint")
        owner = UserRow(email="owner@example.com", hashed_password="x")
        session.add(owner)
        await session.flush()
        session.add(TaskRow(title="leaks?", owner_id=owner.id))
        await session.commit()  # лише SAVEPOINT
        assert await session.scalar(select(func.count()).select_from(TaskRow)) == 1

        await session.close()
        await outer.rollback()

    # Нове з'єднання, нова транзакція: бачить лише те, що справді зафіксовано
    async with test_engine.connect() as fresh:
        assert await fresh.scalar(select(func.count()).select_from(TaskRow)) == 0
