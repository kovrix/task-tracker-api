"""Міграція users.role на базі з даними.

Тут, на відміну від tasks.owner_id, один крок безпечний: у колонки є правильне значення за
замовчуванням. Тести фіксують саме це: наявні користувачі стають 'user', а не NULL чи admin.
"""

import pytest
import pytest_asyncio
from migration_db import MigrationDb
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

BEFORE = "3f474b1b1b8e"  # остання ревізія до users.role


@pytest_asyncio.fixture
async def engine(migration_db: MigrationDb) -> AsyncEngine:
    """База, накочена до ревізії ПЕРЕД users.role, з двома наявними користувачами."""
    engine = await migration_db.start(BEFORE)
    async with engine.begin() as conn:
        for email in ("old1@example.com", "old2@example.com"):
            await conn.execute(
                text("INSERT INTO users (email, hashed_password) VALUES (:e, 'x')"), {"e": email}
            )
    return engine


async def roles(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT role FROM users ORDER BY id"))
        return [row[0] for row in result]


async def test_existing_users_become_plain_users(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await migration_db.alembic("upgrade", "head")

    # Ніхто не стає адміном автоматично, і NULL немає
    assert await roles(engine) == ["user", "user"]


async def test_new_user_without_explicit_role_defaults_to_user(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await migration_db.alembic("upgrade", "head")

    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO users (email, hashed_password) VALUES ('new@example.com', 'x')")
        )

    assert await roles(engine) == ["user", "user", "user"]


async def test_check_accepts_admin_and_rejects_unknown_role(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await migration_db.alembic("upgrade", "head")

    async with engine.begin() as conn:
        await conn.execute(text("UPDATE users SET role = 'admin' WHERE email = 'old1@example.com'"))
    assert await roles(engine) == ["admin", "user"]

    with pytest.raises(IntegrityError, match="ck_users_role_valid"):
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE users SET role = 'root'"))


async def test_downgrade_drops_role_but_keeps_users(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await migration_db.alembic("upgrade", "head")

    await migration_db.alembic("downgrade", BEFORE)

    async with engine.connect() as conn:
        count = (await conn.execute(text("SELECT count(*) FROM users"))).scalar_one()
        has_role = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'users' AND column_name = 'role'"
                )
            )
        ).scalar_one()
    assert count == 2
    assert has_role == 0
