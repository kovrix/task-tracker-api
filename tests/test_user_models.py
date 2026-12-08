from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from task_tracker_api.models import Role, User, UserCreate, UserInDB

NOW = datetime(2026, 12, 4, tzinfo=UTC)


def test_email_is_lowercased() -> None:
    user = UserCreate(email="Alice.Smith@Example.COM", password="password123")  # pyright: ignore[reportArgumentType]

    assert user.email == "alice.smith@example.com"


@pytest.mark.parametrize("email", ["not-an-email", "a@", "@example.com", ""])
def test_invalid_email_rejected(email: str) -> None:
    with pytest.raises(ValidationError, match="email"):
        UserCreate(email=email, password="password123")  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("length", [8, 128])
def test_password_length_bounds_accepted(length: int) -> None:
    user = UserCreate(email="a@example.com", password="x" * length)  # pyright: ignore[reportArgumentType]

    assert len(user.password.get_secret_value()) == length


@pytest.mark.parametrize("length", [7, 129])
def test_password_length_out_of_bounds_rejected(length: int) -> None:
    with pytest.raises(ValidationError, match="password"):
        UserCreate(email="a@example.com", password="x" * length)  # pyright: ignore[reportArgumentType]


def test_password_not_in_repr() -> None:
    user = UserCreate(email="a@example.com", password="super-secret-pw")  # pyright: ignore[reportArgumentType]

    assert "super-secret-pw" not in repr(user)
    assert "super-secret-pw" not in user.model_dump_json()


def test_user_has_no_password_fields() -> None:
    assert set(User.model_fields) == {"id", "email", "is_active", "role", "created_at"}


def test_user_in_db_is_not_a_user_and_hash_hidden_from_repr() -> None:
    user = UserInDB(
        id=1,
        email="a@example.com",  # pyright: ignore[reportArgumentType]
        is_active=True,
        role=Role.USER,
        created_at=NOW,
        hashed_password="$argon2id$secret-hash",
    )

    assert not isinstance(user, User)
    assert "secret-hash" not in repr(user)
    # приведення до User (як у response_model) відкидає хеш
    public = User.model_validate(user, from_attributes=True)
    assert "hashed_password" not in public.model_dump()
    assert "secret-hash" not in public.model_dump_json()


def test_user_create_has_no_role_field_and_ignores_one() -> None:
    assert "role" not in UserCreate.model_fields
    payload = {"email": "a@example.com", "password": "password123", "role": "admin"}

    user = UserCreate.model_validate(payload)

    assert not hasattr(user, "role")
    assert "role" not in user.model_dump()


def test_role_values() -> None:
    assert [r.value for r in Role] == ["user", "admin"]
