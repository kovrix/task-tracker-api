"""Ролі через HTTP: GET /admin/users і require_admin (справжній стек, без підміни залежностей)."""

from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from task_tracker_api.db import UserRow

AuthHeaders = Callable[[str], Awaitable[dict[str, str]]]
SessionFactory = async_sessionmaker[AsyncSession]


async def set_role(factory: SessionFactory, email: str, role: str) -> None:
    """Єдиний спосіб зробити адміна: напряму в базі (через API роль не встановлюється)."""
    async with factory() as session:
        await session.execute(update(UserRow).where(UserRow.email == email).values(role=role))
        await session.commit()


async def test_admin_endpoint_requires_authentication(pg_client: AsyncClient) -> None:
    response = await pg_client.get("/admin/users")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_regular_user_gets_403(pg_client: AsyncClient, auth_headers: AuthHeaders) -> None:
    headers = await auth_headers("plain@example.com")

    response = await pg_client.get("/admin/users", headers=headers)

    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}


async def test_admin_lists_users_without_secrets(
    pg_client: AsyncClient, auth_headers: AuthHeaders, patched_session_local: SessionFactory
) -> None:
    admin = await auth_headers("boss@example.com")
    await auth_headers("member@example.com")
    await set_role(patched_session_local, "boss@example.com", "admin")

    response = await pg_client.get("/admin/users", headers=admin)

    assert response.status_code == 200
    users = {u["email"]: u for u in response.json()}
    assert users["boss@example.com"]["role"] == "admin"
    assert users["member@example.com"]["role"] == "user"
    assert all(set(u) == {"id", "email", "is_active", "role", "created_at"} for u in users.values())
    assert "$argon2" not in response.text


async def test_admin_list_is_ordered_and_paginated(
    pg_client: AsyncClient, auth_headers: AuthHeaders, patched_session_local: SessionFactory
) -> None:
    admin = await auth_headers("boss@example.com")
    for i in range(3):
        await auth_headers(f"u{i}@example.com")
    await set_role(patched_session_local, "boss@example.com", "admin")

    everyone = (await pg_client.get("/admin/users", headers=admin)).json()
    page = (await pg_client.get("/admin/users?limit=2&offset=1", headers=admin)).json()

    assert [u["id"] for u in everyone] == sorted(u["id"] for u in everyone)
    assert page == everyone[1:3]


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "offset=-1"])
async def test_admin_list_validates_paging(
    pg_client: AsyncClient,
    auth_headers: AuthHeaders,
    patched_session_local: SessionFactory,
    query: str,
) -> None:
    admin = await auth_headers("boss@example.com")
    await set_role(patched_session_local, "boss@example.com", "admin")

    assert (await pg_client.get(f"/admin/users?{query}", headers=admin)).status_code == 422


async def test_role_change_takes_effect_without_new_token(
    pg_client: AsyncClient, auth_headers: AuthHeaders, patched_session_local: SessionFactory
) -> None:
    """Роль не в токені, а читається з бази на кожен запит: підвищення й пониження миттєві."""
    headers = await auth_headers("flip@example.com")
    assert (await pg_client.get("/admin/users", headers=headers)).status_code == 403

    await set_role(patched_session_local, "flip@example.com", "admin")
    assert (await pg_client.get("/admin/users", headers=headers)).status_code == 200

    await set_role(patched_session_local, "flip@example.com", "user")
    assert (await pg_client.get("/admin/users", headers=headers)).status_code == 403


async def test_deactivated_admin_gets_401_not_403(
    pg_client: AsyncClient, auth_headers: AuthHeaders, patched_session_local: SessionFactory
) -> None:
    headers = await auth_headers("gone@example.com")
    await set_role(patched_session_local, "gone@example.com", "admin")
    async with patched_session_local() as session:
        await session.execute(
            update(UserRow).where(UserRow.email == "gone@example.com").values(is_active=False)
        )
        await session.commit()

    # Спершу автентифікація (get_current_user), і лише потім перевірка ролі
    assert (await pg_client.get("/admin/users", headers=headers)).status_code == 401


async def test_registration_cannot_set_role(
    pg_client: AsyncClient, auth_headers: AuthHeaders
) -> None:
    """Mass assignment: UserCreate не приймає role, зайве поле ігнорується."""
    response = await pg_client.post(
        "/users",
        json={"email": "sneaky@example.com", "password": "correct horse battery", "role": "admin"},
    )

    assert response.status_code == 201
    assert response.json()["role"] == "user"
    headers = await auth_headers("check@example.com")
    assert (await pg_client.get("/admin/users", headers=headers)).status_code == 403


async def test_users_me_exposes_role(
    pg_client: AsyncClient, auth_headers: AuthHeaders, patched_session_local: SessionFactory
) -> None:
    headers = await auth_headers("me@example.com")
    assert (await pg_client.get("/users/me", headers=headers)).json()["role"] == "user"

    await set_role(patched_session_local, "me@example.com", "admin")

    assert (await pg_client.get("/users/me", headers=headers)).json()["role"] == "admin"
