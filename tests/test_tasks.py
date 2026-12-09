from typing import Any

import pytest
from fastapi.testclient import TestClient


def create(client: TestClient, title: str = "Задача") -> dict[str, Any]:
    response = client.post("/tasks", json={"title": title})
    assert response.status_code == 201
    return response.json()


def test_create_task_returns_201_with_id_and_not_done(client: TestClient) -> None:
    response = client.post("/tasks", json={"title": "Купити молоко"})

    assert response.status_code == 201
    body = response.json()
    assert isinstance(body["id"], int)
    assert body["title"] == "Купити молоко"
    assert body["done"] is False


def test_created_task_can_be_fetched_by_id(client: TestClient) -> None:
    created = create(client, "Прочитати книгу")

    response = client.get(f"/tasks/{created['id']}")

    assert response.status_code == 200
    assert response.json() == created


def test_get_missing_task_returns_404(client: TestClient) -> None:
    response = client.get("/tasks/999")

    assert response.status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"title": ""}, id="empty"),
        pytest.param({"title": None}, id="null"),
        pytest.param({"title": "x" * 201}, id="too-long"),
        pytest.param({}, id="missing"),
    ],
)
def test_create_task_with_invalid_title_returns_422(
    client: TestClient, payload: dict[str, Any]
) -> None:
    response = client.post("/tasks", json=payload)

    assert response.status_code == 422


def test_create_task_with_max_length_title_succeeds(client: TestClient) -> None:
    response = client.post("/tasks", json={"title": "x" * 200})

    assert response.status_code == 201


def test_patch_only_done_keeps_title(client: TestClient) -> None:
    created = create(client, "Не чіпати назву")

    response = client.patch(f"/tasks/{created['id']}", json={"done": True})

    assert response.status_code == 200
    assert response.json() == {**created, "done": True}
    assert client.get(f"/tasks/{created['id']}").json()["title"] == "Не чіпати назву"


def test_patch_title_null_returns_422_and_keeps_task(client: TestClient) -> None:
    """Регресія: раніше {"title": null} затирав назву задачі."""
    created = create(client, "Назва")

    response = client.patch(f"/tasks/{created['id']}", json={"title": None})

    assert response.status_code == 422
    assert client.get(f"/tasks/{created['id']}").json() == created


def test_patch_missing_task_returns_404(client: TestClient) -> None:
    response = client.patch("/tasks/999", json={"done": True})

    assert response.status_code == 404


def test_delete_returns_204_then_404(client: TestClient) -> None:
    created = create(client)

    first = client.delete(f"/tasks/{created['id']}")
    second = client.delete(f"/tasks/{created['id']}")

    assert first.status_code == 204
    assert second.status_code == 404
    assert client.get(f"/tasks/{created['id']}").status_code == 404


def test_list_filters_by_done(client: TestClient) -> None:
    a = create(client, "a")
    create(client, "b")
    c = create(client, "c")
    for task in (a, c):
        client.patch(f"/tasks/{task['id']}", json={"done": True})

    response = client.get("/tasks", params={"done": True})

    assert response.status_code == 200
    body = response.json()
    assert [t["title"] for t in body] == ["a", "c"]
    assert all(t["done"] is True for t in body)


@pytest.mark.parametrize(
    ("limit", "offset", "expected"),
    [
        (2, 0, ["t0", "t1"]),
        (2, 2, ["t2", "t3"]),
        (10, 3, ["t3", "t4"]),
        (10, 5, []),
    ],
)
def test_list_limit_and_offset(
    client: TestClient, limit: int, offset: int, expected: list[str]
) -> None:
    for i in range(5):
        create(client, f"t{i}")

    response = client.get("/tasks", params={"limit": limit, "offset": offset})

    assert response.status_code == 200
    assert [t["title"] for t in response.json()] == expected


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"offset": -1}])
def test_list_rejects_out_of_range_pagination(client: TestClient, params: dict[str, int]) -> None:
    response = client.get("/tasks", params=params)

    assert response.status_code == 422


def test_health_returns_ok(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"postgres": "ok", "redis": "ok"}}
