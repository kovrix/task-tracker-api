import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from task_tracker_api.security import verify_password
from task_tracker_api.user_repository import PostgresUserRepository

PASSWORD = "correct horse battery"


async def register(
    client: AsyncClient, email: str = "a@example.com", password: str = PASSWORD
) -> Response:
    return await client.post("/users", json={"email": email, "password": password})


async def test_register_returns_201_without_secrets(pg_client: AsyncClient) -> None:
    response = await register(pg_client)

    assert response.status_code == 201
    body = response.json()
    assert "password" not in body
    assert "hashed_password" not in body
    assert set(body) == {"id", "email", "is_active", "role", "created_at"}
    assert body["email"] == "a@example.com"
    assert body["is_active"] is True
    assert body["role"] == "user"
    assert PASSWORD not in response.text


async def test_password_is_stored_as_verifiable_argon2_hash(
    pg_client: AsyncClient, patched_session_local: async_sessionmaker[AsyncSession]
) -> None:
    await register(pg_client)

    async with patched_session_local() as session:
        stored = await PostgresUserRepository(session).get_by_email("a@example.com")

    assert stored is not None
    assert stored.hashed_password != PASSWORD
    assert stored.hashed_password.startswith("$argon2")
    assert await verify_password(PASSWORD, stored.hashed_password) is True
    assert await verify_password("wrong password", stored.hashed_password) is False


async def test_email_is_normalized_to_lowercase(pg_client: AsyncClient) -> None:
    response = await register(pg_client, email="Alice@Example.COM")

    assert response.json()["email"] == "alice@example.com"


async def test_duplicate_email_returns_409(pg_client: AsyncClient) -> None:
    assert (await register(pg_client)).status_code == 201

    response = await register(pg_client)

    assert response.status_code == 409
    assert response.json() == {"detail": "Email already registered"}


async def test_duplicate_email_in_other_case_returns_409(pg_client: AsyncClient) -> None:
    assert (await register(pg_client, email="a@x.com")).status_code == 201

    response = await register(pg_client, email="A@X.com")

    assert response.status_code == 409


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("a@example.com", "x" * 7),
        ("a@example.com", "x" * 129),
        ("not-an-email", PASSWORD),
        ("a@", PASSWORD),
    ],
    ids=["short-password", "long-password", "email-without-at", "email-without-domain"],
)
async def test_invalid_input_returns_422(pg_client: AsyncClient, email: str, password: str) -> None:
    response = await register(pg_client, email=email, password=password)

    assert response.status_code == 422


async def test_get_by_email_returns_none_for_unknown_email(
    pg_client: AsyncClient, patched_session_local: async_sessionmaker[AsyncSession]
) -> None:
    await register(pg_client, email="known@example.com")

    async with patched_session_local() as session:
        assert await PostgresUserRepository(session).get_by_email("unknown@example.com") is None


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "a@example.com", "password": "q9z!x"},
        {"email": "a@example.com", "password": "x" * 129},
        # відсутній email: стандартний input містив би все тіло, разом із паролем
        {"password": "hunter2-hunter2"},
        {"email": "not-an-email", "password": "hunter2-hunter2"},
    ],
    ids=["short", "too-long", "missing-email", "bad-email"],
)
async def test_422_does_not_echo_password(pg_client: AsyncClient, payload: dict[str, str]) -> None:
    response = await pg_client.post("/users", json=payload)

    assert response.status_code == 422
    assert payload["password"] not in response.text
    for error in response.json()["detail"]:
        assert "input" not in error
        assert error["loc"] and error["msg"]  # корисна інформація лишається
