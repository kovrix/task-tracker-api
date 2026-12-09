"""Міграція users.welcome_email_sent_at на базі з даними: NULL означає «листа не було»."""

import pytest_asyncio
from migration_db import MigrationDb
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

BEFORE = "39e9ac5d422a"  # остання ревізія до welcome_email_sent_at


@pytest_asyncio.fixture
async def engine(migration_db: MigrationDb) -> AsyncEngine:
    engine = await migration_db.start(BEFORE)
    async with engine.begin() as conn:
        for email in ("old1@example.com", "old2@example.com"):
            await conn.execute(
                text("INSERT INTO users (email, hashed_password) VALUES (:e, 'x')"), {"e": email}
            )
    return engine


async def marks(engine: AsyncEngine) -> list[object]:
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT welcome_email_sent_at FROM users ORDER BY id"))
        return [row[0] for row in result]


async def test_existing_users_have_no_mark(engine: AsyncEngine, migration_db: MigrationDb) -> None:
    await migration_db.alembic("upgrade", "head")

    # NULL, а не «надіслано»: вони листа справді не отримували
    assert await marks(engine) == [None, None]


async def test_mark_can_be_set_and_new_users_start_unmarked(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await migration_db.alembic("upgrade", "head")

    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET welcome_email_sent_at = now() WHERE email = 'old1@example.com'")
        )
        await conn.execute(
            text("INSERT INTO users (email, hashed_password) VALUES ('new@example.com', 'x')")
        )

    result = await marks(engine)
    assert [m is not None for m in result] == [True, False, False]


async def test_downgrade_drops_column_but_keeps_users(
    engine: AsyncEngine, migration_db: MigrationDb
) -> None:
    await migration_db.alembic("upgrade", "head")

    await migration_db.alembic("downgrade", BEFORE)

    async with engine.connect() as conn:
        users = (await conn.execute(text("SELECT count(*) FROM users"))).scalar_one()
        column = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name = 'users' AND column_name = 'welcome_email_sent_at'"
                )
            )
        ).scalar_one()
    assert (users, column) == (2, 0)
