import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from task_tracker_api.db import UserRow


async def test_duplicate_email_violates_unique_constraint(db_session: AsyncSession) -> None:
    db_session.add(UserRow(email="a@example.com", hashed_password="hash-1"))
    await db_session.flush()

    db_session.add(UserRow(email="a@example.com", hashed_password="hash-2"))

    with pytest.raises(IntegrityError) as exc:
        await db_session.flush()

    # Ім'я з naming_convention: uq_<таблиця>_<колонка>
    assert "uq_users_email" in str(exc.value)


async def test_user_defaults(db_session: AsyncSession) -> None:
    user = UserRow(email="b@example.com", hashed_password="hash")
    db_session.add(user)
    await db_session.flush()
    await db_session.refresh(user)

    assert user.is_active is True
    assert user.created_at is not None
