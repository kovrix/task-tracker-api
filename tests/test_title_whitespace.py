import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize("title", ["   ", "\t", " \n "])
def test_create_rejects_whitespace_only_title(client: TestClient, title: str) -> None:
    response = client.post("/tasks", json={"title": title})

    assert response.status_code == 422


def test_create_strips_surrounding_whitespace(client: TestClient) -> None:
    response = client.post("/tasks", json={"title": "  Купити хліб \n"})

    assert response.status_code == 201
    assert response.json()["title"] == "Купити хліб"


def test_title_length_limit_applies_after_strip(client: TestClient) -> None:
    response = client.post("/tasks", json={"title": " " + "x" * 200 + " "})

    assert response.status_code == 201


def test_patch_rejects_whitespace_only_title(client: TestClient) -> None:
    created = client.post("/tasks", json={"title": "Назва"}).json()

    response = client.patch(f"/tasks/{created['id']}", json={"title": "   "})

    assert response.status_code == 422
    assert client.get(f"/tasks/{created['id']}").json()["title"] == "Назва"


def test_patch_strips_title(client: TestClient) -> None:
    created = client.post("/tasks", json={"title": "Назва"}).json()

    response = client.patch(f"/tasks/{created['id']}", json={"title": "  Нова  "})

    assert response.json()["title"] == "Нова"
