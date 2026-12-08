"""API на справжньому get_repository (PostgresTaskRepository через get_session).

Запити йдуть у тому ж циклі подій, що й тест (httpx + ASGITransport), бо з'єднання asyncpg
прив'язане до свого циклу. SessionLocal підміняється фабрикою на з'єднанні тестової бази із
зовнішньою транзакцією, яку відкочуємо в кінці: commit() у get_session звільняє SAVEPOINT.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from fastapi.routing import APIRoute
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import Message

from task_tracker_api.api import app

AuthHeaders = Callable[[str], Awaitable[dict[str, str]]]


@pytest_asyncio.fixture
async def authed_client(pg_client: AsyncClient, auth_headers: AuthHeaders) -> AsyncClient:
    """pg_client із заголовком Authorization користувача me@example.com."""
    pg_client.headers.update(await auth_headers("me@example.com"))
    return pg_client


async def test_crud_roundtrip_persists_between_requests(authed_client: AsyncClient) -> None:
    pg_client = authed_client
    created = (await pg_client.post("/tasks", json={"title": "  Купити молоко  "})).json()
    assert created["title"] == "Купити молоко"  # Pydantic обрізав пробіли

    assert (await pg_client.get(f"/tasks/{created['id']}")).json() == created

    patched = await pg_client.patch(f"/tasks/{created['id']}", json={"done": True})
    assert patched.json() == created | {"done": True}

    listed = (await pg_client.get("/tasks", params={"done": True})).json()
    assert listed == [patched.json()]

    assert (await pg_client.delete(f"/tasks/{created['id']}")).status_code == 204
    assert (await pg_client.get(f"/tasks/{created['id']}")).status_code == 404


async def test_missing_task_is_404_with_domain_message(authed_client: AsyncClient) -> None:
    response = await authed_client.get("/tasks/999999")

    assert response.status_code == 404
    assert response.json() == {"detail": "Task 999999 not found"}


@pytest.mark.parametrize("title", ["", "   ", "\t\n"])
async def test_blank_title_is_422_and_nothing_is_saved(
    authed_client: AsyncClient, title: str
) -> None:
    response = await authed_client.post("/tasks", json={"title": title})

    assert response.status_code == 422
    assert (await authed_client.get("/tasks")).json() == []  # у базу нічого не потрапило


@pytest.mark.usefixtures("patched_session_local")
async def test_commit_happens_before_response_is_sent(
    connection: AsyncConnection, auth_headers: AuthHeaders
) -> None:
    """scope="function": RELEASE SAVEPOINT (commit сесії) іде раніше за http.response.start."""
    # Користувач і токен готуємо ДО підписки на події: нас цікавить лише POST /tasks
    authorization = (await auth_headers("order@example.com"))["Authorization"]
    events: list[str] = []

    @event.listens_for(connection.sync_connection, "before_cursor_execute")
    def on_execute(*args: Any) -> None:  # (conn, cursor, statement, ...)
        if str(args[2]).startswith("RELEASE SAVEPOINT"):
            events.append("commit")

    body = json.dumps({"title": "order"}).encode()
    sent_body = False

    async def receive() -> Message:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            events.append("response.start")

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/tasks",
        "raw_path": b"/tasks",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"host", b"test"),
            (b"authorization", authorization.encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    try:
        await app(scope, receive, send)
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", on_execute)

    assert events == ["commit", "response.start"]


# --- Автентифікація й ізоляція власників через HTTP ---


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/tasks"),
        ("POST", "/tasks"),
        ("GET", "/tasks/1"),
        ("PATCH", "/tasks/1"),
        ("DELETE", "/tasks/1"),
    ],
)
async def test_tasks_require_authentication(pg_client: AsyncClient, method: str, path: str) -> None:
    response = await pg_client.request(method, path, json={"title": "x"})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_user_cannot_see_or_touch_anothers_task(
    pg_client: AsyncClient, auth_headers: AuthHeaders
) -> None:
    alice = await auth_headers("alice@example.com")
    bob = await auth_headers("bob@example.com")
    task = (await pg_client.post("/tasks", json={"title": "alice's"}, headers=alice)).json()
    url = f"/tasks/{task['id']}"

    # Для Боба чужа задача виглядає так само, як неіснуюча: 404, а не 403
    for response in (
        await pg_client.get(url, headers=bob),
        await pg_client.patch(url, json={"done": True}, headers=bob),
        await pg_client.delete(url, headers=bob),
    ):
        assert response.status_code == 404
        assert response.json() == {"detail": f"Task {task['id']} not found"}
    assert (await pg_client.get("/tasks", headers=bob)).json() == []

    # Задача Аліси ціла й не змінена
    assert (await pg_client.get(url, headers=alice)).json() == task
    assert (await pg_client.get("/tasks", headers=alice)).json() == [task]


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [("GET", {}), ("PATCH", {"json": {"done": True}}), ("DELETE", {})],
    ids=["get", "patch", "delete"],
)
async def test_foreign_and_missing_task_give_identical_404(
    pg_client: AsyncClient, auth_headers: AuthHeaders, method: str, kwargs: dict[str, Any]
) -> None:
    alice = await auth_headers("alice@example.com")
    bob = await auth_headers("bob@example.com")
    foreign_id = (await pg_client.post("/tasks", json={"title": "x"}, headers=alice)).json()["id"]
    missing_id = 999_999
    assert foreign_id != missing_id

    foreign = await pg_client.request(method, f"/tasks/{foreign_id}", headers=bob, **kwargs)
    missing = await pg_client.request(method, f"/tasks/{missing_id}", headers=bob, **kwargs)

    def shape(response: Any, task_id: int) -> tuple[int, str, dict[str, str]]:
        # Різняться лише id, який клієнт сам передав; решта (статус, текст, заголовки) однакова.
        # content-length залежить від довжини id, date і x-process-time від часу
        volatile = {"content-length", "date", "x-process-time"}
        headers = {k: v for k, v in response.headers.items() if k not in volatile}
        return response.status_code, response.text.replace(str(task_id), "{id}"), headers

    assert foreign.status_code == 404
    assert shape(foreign, foreign_id) == shape(missing, missing_id)


def task_routes() -> list[tuple[str, str]]:
    """(метод, шлях) для кожного маршруту /tasks* із самого застосунку, а не списком вручну:
    новий маршрут /tasks/... потрапить у перевірку автоматично."""
    return sorted(
        (method, route.path.replace("{task_id}", "1"))
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/tasks")
        for method in route.methods or ()
    )


def test_task_routes_enumeration_is_not_vacuous() -> None:
    # Якщо маршрути перейменують і перелік спорожніє, параметризований тест нижче мовчки
    # перевіряв би нічого
    known = {
        ("GET", "/tasks"),
        ("POST", "/tasks"),
        ("GET", "/tasks/1"),
        ("PATCH", "/tasks/1"),
        ("DELETE", "/tasks/1"),
    }
    assert known <= set(task_routes())


@pytest.mark.parametrize(("method", "path"), task_routes())
async def test_every_tasks_route_returns_401_without_token(
    pg_client: AsyncClient, method: str, path: str
) -> None:
    response = await pg_client.request(method, path, json={"title": "x"})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_lists_are_isolated_when_both_users_have_tasks(
    pg_client: AsyncClient, auth_headers: AuthHeaders
) -> None:
    alice = await auth_headers("alice@example.com")
    bob = await auth_headers("bob@example.com")
    alices: list[dict[str, Any]] = []
    bobs: list[dict[str, Any]] = []
    for i in range(3):  # задачі перемішані за id
        alices.append(
            (await pg_client.post("/tasks", json={"title": f"a{i}"}, headers=alice)).json()
        )
        bobs.append((await pg_client.post("/tasks", json={"title": f"b{i}"}, headers=bob)).json())

    assert (await pg_client.get("/tasks", headers=alice)).json() == alices
    assert (await pg_client.get("/tasks", headers=bob)).json() == bobs
    # Пагінація й фільтр теж рахуються лише по своїх
    page = (await pg_client.get("/tasks?limit=1&offset=1", headers=alice)).json()
    assert page == [alices[1]]
    await pg_client.patch(f"/tasks/{bobs[0]['id']}", json={"done": True}, headers=bob)
    assert (await pg_client.get("/tasks?done=true", headers=alice)).json() == []
    assert [t["id"] for t in (await pg_client.get("/tasks?done=true", headers=bob)).json()] == [
        bobs[0]["id"]
    ]
