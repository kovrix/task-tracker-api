import logging

import pytest
from fastapi.testclient import TestClient

FRONTEND = "http://localhost:5173"


def preflight(client: TestClient, origin: str, method: str = "POST") -> dict[str, str]:
    response = client.options(
        "/tasks",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    return dict(response.headers)


def test_simple_request_from_frontend_gets_cors_headers(client: TestClient) -> None:
    response = client.get("/tasks", headers={"Origin": FRONTEND})

    assert response.headers["access-control-allow-origin"] == FRONTEND
    assert "X-Process-Time" in response.headers["access-control-expose-headers"]


def test_request_from_other_origin_gets_no_cors_headers(client: TestClient) -> None:
    response = client.get("/tasks", headers={"Origin": "http://evil.example"})

    # Сервер відповідає, але без дозволу браузер не віддасть відповідь сторінці
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
def test_preflight_allows_frontend(client: TestClient, method: str) -> None:
    headers = preflight(client, FRONTEND, method)

    assert headers["access-control-allow-origin"] == FRONTEND
    assert method in headers["access-control-allow-methods"]


def test_preflight_rejects_other_origin(client: TestClient) -> None:
    response = client.options(
        "/tasks",
        headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "POST"},
    )

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


def test_preflight_rejects_unlisted_method(client: TestClient) -> None:
    response = client.options(
        "/tasks", headers={"Origin": FRONTEND, "Access-Control-Request-Method": "PUT"}
    )

    assert response.status_code == 400


def test_preflight_is_logged(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="task_tracker_api.api"):
        preflight(client, FRONTEND)

    assert any(r.getMessage().startswith("OPTIONS /tasks → 200") for r in caplog.records)


def test_preflight_allows_authorization_header(client: TestClient) -> None:
    response = client.options(
        "/users/me",
        headers={
            "Origin": FRONTEND,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        },
    )

    assert response.status_code == 200
    assert "authorization" in response.headers["access-control-allow-headers"].lower()
