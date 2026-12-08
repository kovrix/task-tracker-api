import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from task_tracker_api.errors import EmailAlreadyExistsError
from task_tracker_api.models import MAX_ID, Role
from task_tracker_api.user_repository import PostgresUserRepository


@pytest.fixture
def user_repo(db_session: AsyncSession) -> PostgresUserRepository:
    return PostgresUserRepository(db_session)


async def test_get_by_email_returns_none_when_missing(user_repo: PostgresUserRepository) -> None:
    assert await user_repo.get_by_email("nobody@example.com") is None


async def test_add_then_get_by_email(user_repo: PostgresUserRepository) -> None:
    created = await user_repo.add("a@example.com", "hash-1")

    found = await user_repo.get_by_email("a@example.com")

    assert found == created
    assert found is not None
    assert found.hashed_password == "hash-1"
    assert found.is_active is True


async def test_add_duplicate_email_raises_domain_error(user_repo: PostgresUserRepository) -> None:
    await user_repo.add("a@example.com", "hash-1")

    with pytest.raises(EmailAlreadyExistsError) as exc:
        await user_repo.add("a@example.com", "hash-2")

    assert exc.value.email == "a@example.com"


async def test_session_stays_usable_after_duplicate(user_repo: PostgresUserRepository) -> None:
    first = await user_repo.add("a@example.com", "hash-1")
    with pytest.raises(EmailAlreadyExistsError):
        await user_repo.add("a@example.com", "hash-2")

    # без SAVEPOINT транзакція була б у стані aborted, і ці виклики впали б
    other = await user_repo.add("b@example.com", "hash-3")
    assert await user_repo.get_by_email("a@example.com") == first
    assert other.email == "b@example.com"


async def test_other_integrity_errors_are_not_swallowed(
    user_repo: PostgresUserRepository,
) -> None:
    from sqlalchemy.exc import IntegrityError

    # NOT NULL порушує інше обмеження: це не «email зайнятий»
    with pytest.raises(IntegrityError):
        await user_repo.add("c@example.com", None)  # pyright: ignore[reportArgumentType]


async def test_get_by_id_returns_user(user_repo: PostgresUserRepository) -> None:
    created = await user_repo.add("a@example.com", "hash-1")

    assert await user_repo.get_by_id(created.id) == created


async def test_get_by_id_returns_none_when_missing(user_repo: PostgresUserRepository) -> None:
    assert await user_repo.get_by_id(999_999) is None


@pytest.mark.parametrize("user_id", [0, -1, MAX_ID + 1, 10**30], ids=repr)
async def test_get_by_id_out_of_column_range_returns_none(
    user_repo: PostgresUserRepository, user_id: int
) -> None:
    # без перевірки діапазону драйвер кинув би виняток (int4 overflow), а не повернув None
    assert await user_repo.get_by_id(user_id) is None


async def test_get_by_id_max_valid_id_returns_none_when_absent(
    user_repo: PostgresUserRepository,
) -> None:
    assert await user_repo.get_by_id(MAX_ID) is None


async def test_new_user_has_role_user(user_repo: PostgresUserRepository) -> None:
    created = await user_repo.add("a@example.com", "hash-1")

    assert created.role is Role.USER
    found = await user_repo.get_by_email("a@example.com")
    assert found is not None
    assert found.role is Role.USER


async def test_list_users_is_ordered_and_paginated(user_repo: PostgresUserRepository) -> None:
    created = [await user_repo.add(f"u{i}@example.com", "h") for i in range(4)]

    assert await user_repo.list_users() == created
    assert await user_repo.list_users(limit=2, offset=1) == created[1:3]
    assert await user_repo.list_users(offset=10) == []
