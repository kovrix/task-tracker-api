from typing import Any

import pytest
from fastapi.testclient import TestClient


def spec(client: TestClient) -> dict[str, Any]:
    return client.get("/openapi.json").json()


def test_users_me_is_protected_and_documents_401(client: TestClient) -> None:
    operation = spec(client)["paths"]["/users/me"]["get"]

    # security → Swagger показує замок і кнопку Authorize
    assert operation["security"] == [{"OAuth2PasswordBearer": []}]
    assert "401" in operation["responses"]


def test_login_documents_401_and_is_not_protected(client: TestClient) -> None:
    operation = spec(client)["paths"]["/auth/token"]["post"]

    assert "401" in operation["responses"]
    assert "security" not in operation


def test_oauth2_scheme_points_to_token_endpoint(client: TestClient) -> None:
    scheme = spec(client)["components"]["securitySchemes"]["OAuth2PasswordBearer"]

    assert scheme["flows"]["password"]["tokenUrl"] == "/auth/token"


def test_admin_routes_are_protected_and_document_401_and_403(client: TestClient) -> None:
    operation = spec(client)["paths"]["/admin/users"]["get"]

    assert operation["security"] == [{"OAuth2PasswordBearer": []}]
    assert {"401", "403"} <= set(operation["responses"])


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/auth/token"),
        ("post", "/users"),
        ("get", "/users/me"),
        ("get", "/admin/users"),
        ("get", "/tasks"),
        ("post", "/tasks"),
        ("get", "/tasks/{task_id}"),
        ("patch", "/tasks/{task_id}"),
        ("delete", "/tasks/{task_id}"),
    ],
)
def test_limited_routes_document_429_with_retry_after(
    client: TestClient, method: str, path: str
) -> None:
    response = spec(client)["paths"][path][method]["responses"]["429"]

    assert "Retry-After" in response["headers"]
    assert response["headers"]["Retry-After"]["schema"]["type"] == "integer"
