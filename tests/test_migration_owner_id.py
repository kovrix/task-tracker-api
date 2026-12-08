"""Міграція tasks.owner_id на базі з даними.

Звичайна тестова база будується з міграцій на ПОРОЖНІХ таблицях, тому однокрокова версія
(add_column nullable=False) пройшла б там, але впала б на реальній базі. Ці тести
накочують міграцію на таблицю, де вже є рядки.
"""

import pytest
import pytest_asyncio
from migration_db import MigrationDb
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

BEFORE = "83daddfd72ce"  # остання ревізія до owner_id


@pytest_asyncio.fixture
async def engine(migration_db: MigrationDb) -> AsyncEngine:
    """База, накочена до ревізії ПЕРЕД owner_id."""
    return await migration_db.start(BEFORE)


async def scalar(engine: AsyncEngine, sql: str) -> object:
    async with engine.connect() as conn:
        return (await conn.execute(text(sql))).scalar_one()


async def seed(engine: AsyncEngine, *, users: int, tasks: int) -> None:
    async with engine.begin() as conn:
        for i in range(1, users + 1):
            await conn.execute(
                text("INSERT INTO users (email, hashed_password) VALUES (:e, 'x')"),
                {"e": f"user{i}@example.com"},
            )
        for i in range(tasks):
            await conn.execute(text("INSERT INTO tasks (title) VALUES (:t)"), {"t": f"task {i}"})


async def has_owner_column(engine: AsyncEngine) -> bool:
    count = await scalar(
        engine,
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'tasks' AND column_name = 'owner_id'",
    )
    return count == 1


async def test_existing_tasks_are_assigned_to_earliest_user(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await seed(engine, users=2, tasks=3)
    earliest = await scalar(engine, "SELECT min(id) FROM users")

    await migration_db.alembic("upgrade", "head")

    assert await scalar(engine, "SELECT count(*) FROM tasks") == 3
    assert await scalar(engine, "SELECT count(DISTINCT owner_id) FROM tasks") == 1
    assert await scalar(engine, "SELECT min(owner_id) FROM tasks") == earliest
    assert (
        await scalar(
            engine,
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'tasks' AND column_name = 'owner_id'",
        )
        == "NO"
    )


async def test_fk_cascades_and_index_exists(engine: AsyncEngine, migration_db: MigrationDb) -> None:
    await seed(engine, users=1, tasks=1)
    await migration_db.alembic("upgrade", "head")

    # confdeltype 'c' = ON DELETE CASCADE
    assert (
        await scalar(
            engine,
            "SELECT confdeltype::text FROM pg_constraint WHERE conname = 'fk_tasks_owner_id_users'",
        )
        == "c"
    )
    assert (
        await scalar(
            engine, "SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_tasks_owner_id'"
        )
        == 1
    )

    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM users"))
    assert await scalar(engine, "SELECT count(*) FROM tasks") == 0


async def test_upgrade_on_empty_tasks_needs_no_users(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await migration_db.alembic("upgrade", "head")

    assert await has_owner_column(engine)


async def test_tasks_without_any_user_stops_with_clear_error_and_rolls_back(
    engine: AsyncEngine,
    migration_db: MigrationDb,
) -> None:
    await seed(engine, users=0, tasks=2)

    with pytest.raises(RuntimeError, match="users порожня"):
        await migration_db.alembic("upgrade", "head")

    # DDL транзакційний: колонка не лишилась напівдодана, дані цілі
    assert not await has_owner_column(engine)
    assert await scalar(engine, "SELECT count(*) FROM tasks") == 2


async def test_downgrade_drops_owner_but_keeps_tasks(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await seed(engine, users=1, tasks=3)
    await migration_db.alembic("upgrade", "head")

    await migration_db.alembic("downgrade", BEFORE)

    assert not await has_owner_column(engine)
    assert await scalar(engine, "SELECT count(*) FROM tasks") == 3
