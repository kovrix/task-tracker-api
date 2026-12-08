import time
from datetime import timedelta
from typing import Any

import jwt
import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from task_tracker_api.db import UserRow
from task_tracker_api.security import create_access_token, decode_access_token
from task_tracker_api.settings import get_settings

EMAIL = "alice@example.com"
PASSWORD = "correct horse battery"


async def register(client: AsyncClient, email: str = EMAIL, password: str = PASSWORD) -> int:
    response = await client.post("/users", json={"email": email, "password": password})
    assert response.status_code == 201
    return response.json()["id"]


async def login(client: AsyncClient, username: str = EMAIL, password: str = PASSWORD) -> Response:
    # стандартна форма OAuth2, не JSON
    return await client.post("/auth/token", data={"username": username, "password": password})


async def token_for(client: AsyncClient, email: str = EMAIL) -> str:
    response = await login(client, email)
    assert response.status_code == 200
    return response.json()["access_token"]


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def assert_unauthorized(response: Response) -> None:
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {"detail": "Invalid credentials"}


def assert_same_response(a: Response, b: Response) -> None:
    assert a.status_code == b.status_code
    assert a.json() == b.json()
    assert a.headers["www-authenticate"] == b.headers["www-authenticate"]


def forge_token(user_id: int | str, key: str | None = None, **payload: Any) -> str:
    """Токен із довільними claims; за замовчуванням підписаний справжнім секретом."""
    secret = key or get_settings().jwt_secret.get_secret_value()
    return jwt.encode(payload | {"sub": str(user_id)}, secret, algorithm="HS256")  # pyright: ignore[reportUnknownMemberType]


# --- POST /auth/token ---


async def test_login_returns_bearer_token_for_that_user(pg_client: AsyncClient) -> None:
    user_id = await register(pg_client)

    response = await login(pg_client)

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert decode_access_token(body["access_token"]) == user_id


async def test_login_token_has_sub_and_expiry_from_settings(pg_client: AsyncClient) -> None:
    user_id = await register(pg_client)

    token = (await login(pg_client)).json()["access_token"]

    claims = jwt.decode(token, options={"verify_signature": False})  # pyright: ignore[reportUnknownMemberType]
    assert claims["sub"] == str(user_id)
    ttl = get_settings().access_token_expire_minutes * 60
    assert abs(claims["exp"] - (time.time() + ttl)) < 10


async def test_login_email_is_case_insensitive(pg_client: AsyncClient) -> None:
    await register(pg_client)

    assert (await login(pg_client, username="ALICE@Example.com")).status_code == 200


async def test_login_wrong_password_returns_401(pg_client: AsyncClient) -> None:
    await register(pg_client)

    assert_unauthorized(await login(pg_client, password="wrong password"))


async def test_login_unknown_email_returns_same_401(pg_client: AsyncClient) -> None:
    await register(pg_client)

    unknown = await login(pg_client, username="nobody@example.com")
    wrong_password = await login(pg_client, password="wrong password")

    assert_unauthorized(unknown)
    assert_same_response(unknown, wrong_password)  # не видно, чи існує email


@pytest.mark.parametrize(
    "username",
    ["a\x00b@x.com", "\x00", "alice@example.com\x00", "not-an-email", " ", "a@", "x" * 300],
    ids=["nul-inside", "nul-only", "nul-suffix", "no-at", "space", "no-domain", "long"],
)
async def test_login_malformed_username_returns_same_401(
    pg_client: AsyncClient, username: str
) -> None:
    """Сміття в username не доходить до бази (asyncpg кидає на \\x00 і дає 500) і не
    відрізняється від звичайної невдачі логіну."""
    await register(pg_client)

    response = await login(pg_client, username=username)
    wrong_password = await login(pg_client, password="wrong password")

    assert_unauthorized(response)
    assert_same_response(response, wrong_password)


async def test_login_empty_username_is_rejected_by_the_form_with_422(
    pg_client: AsyncClient,
) -> None:
    # порожнє значення форма FastAPI вважає відсутнім полем; до нашого коду й бази не доходить
    response = await login(pg_client, username="")

    assert response.status_code == 422


async def test_login_password_with_nul_returns_401(pg_client: AsyncClient) -> None:
    await register(pg_client)

    assert_unauthorized(await login(pg_client, password="pass\x00word"))


async def test_login_inactive_user_returns_401(
    pg_client: AsyncClient, patched_session_local: async_sessionmaker[AsyncSession]
) -> None:
    user_id = await register(pg_client)
    async with patched_session_local() as session:
        await session.execute(update(UserRow).where(UserRow.id == user_id).values(is_active=False))
        await session.commit()

    inactive = await login(pg_client)  # правильний пароль
    wrong_password = await login(pg_client, password="wrong password")

    assert_unauthorized(inactive)
    assert_same_response(inactive, wrong_password)


async def test_login_missing_password_returns_422_without_echo(pg_client: AsyncClient) -> None:
    response = await pg_client.post("/auth/token", data={"username": EMAIL})

    assert response.status_code == 422
    assert EMAIL not in response.text


# --- GET /users/me ---


async def test_me_returns_current_user_without_secrets(pg_client: AsyncClient) -> None:
    user_id = await register(pg_client)
    token = await token_for(pg_client)

    response = await pg_client.get("/users/me", headers=bearer(token))

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"id", "email", "is_active", "role", "created_at"}
    assert "hashed_password" not in body
    assert "password" not in body
    assert "$argon2" not in response.text
    assert body["id"] == user_id
    assert body["email"] == EMAIL


async def test_me_without_token_returns_401(pg_client: AsyncClient) -> None:
    assert_unauthorized(await pg_client.get("/users/me"))


@pytest.mark.parametrize(
    "header",
    ["Bearer", "Bearer garbage", "Bearer a.b.c", "Basic dXNlcjpwYXNz", "garbage", ""],
)
async def test_me_with_malformed_authorization_returns_401(
    pg_client: AsyncClient, header: str
) -> None:
    assert_unauthorized(await pg_client.get("/users/me", headers={"Authorization": header}))


async def test_me_with_expired_token_returns_401(pg_client: AsyncClient) -> None:
    user_id = await register(pg_client)
    token = create_access_token(user_id, expires_delta=timedelta(seconds=-60))

    assert_unauthorized(await pg_client.get("/users/me", headers=bearer(token)))


async def test_forged_token_helper_is_accepted_when_valid(pg_client: AsyncClient) -> None:
    """Контроль: forge_token дає прийнятний токен, тож 401 у сусідніх тестах через
    чужий секрет чи відсутність exp, а не через криву підробку."""
    user_id = await register(pg_client)
    token = forge_token(user_id, exp=int(time.time()) + 300)

    response = await pg_client.get("/users/me", headers=bearer(token))

    assert response.status_code == 200
    assert response.json()["id"] == user_id


async def test_me_with_token_signed_by_foreign_secret_returns_401(
    pg_client: AsyncClient,
) -> None:
    user_id = await register(pg_client)
    exp = int(time.time()) + 300
    token = forge_token(user_id, key="a-foreign-secret-that-is-long-enough-12345", exp=exp)

    assert_unauthorized(await pg_client.get("/users/me", headers=bearer(token)))


@pytest.mark.parametrize(
    "sub", ["9" * 30, str(2**31), "9" * 5000], ids=["30-nines", "2**31", "5000-digits"]
)
async def test_me_with_out_of_range_sub_returns_401(pg_client: AsyncClient, sub: str) -> None:
    """Токен із правильним підписом, але sub поза int4: до Postgres такий id не має доходити."""
    await register(pg_client)
    token = forge_token(sub, exp=int(time.time()) + 300)

    assert_unauthorized(await pg_client.get("/users/me", headers=bearer(token)))


async def test_me_with_token_without_exp_returns_401(pg_client: AsyncClient) -> None:
    user_id = await register(pg_client)
    token = forge_token(user_id)  # підпис справжній, але строку дії немає

    assert_unauthorized(await pg_client.get("/users/me", headers=bearer(token)))


async def test_me_with_tampered_token_returns_401(pg_client: AsyncClient) -> None:
    await register(pg_client)
    header, payload, signature = (await token_for(pg_client)).split(".")
    tampered = f"{header}.{payload[:-2]}AA.{signature}"

    assert_unauthorized(await pg_client.get("/users/me", headers=bearer(tampered)))


async def test_me_for_deleted_user_returns_401(
    pg_client: AsyncClient, patched_session_local: async_sessionmaker[AsyncSession]
) -> None:
    user_id = await register(pg_client)
    token = await token_for(pg_client)
    async with patched_session_local() as session:
        await session.execute(delete(UserRow).where(UserRow.id == user_id))
        await session.commit()

    # підпис правильний, але користувача вже немає: саме тому йдемо в базу
    assert_unauthorized(await pg_client.get("/users/me", headers=bearer(token)))


async def test_me_for_deactivated_user_returns_401(
    pg_client: AsyncClient, patched_session_local: async_sessionmaker[AsyncSession]
) -> None:
    user_id = await register(pg_client)
    token = await token_for(pg_client)
    async with patched_session_local() as session:
        await session.execute(update(UserRow).where(UserRow.id == user_id).values(is_active=False))
        await session.commit()

    assert_unauthorized(await pg_client.get("/users/me", headers=bearer(token)))
