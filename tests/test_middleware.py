import logging
import re

import pytest
from fastapi.testclient import TestClient

LOG_PATTERN = re.compile(r"^(GET|POST|PATCH|DELETE) (\S+) → (\d{3}) \(\d+\.\dms\)$")


def test_adds_process_time_header(client: TestClient) -> None:
    response = client.get("/health")

    assert re.fullmatch(r"\d+\.\dms", response.headers["X-Process-Time"])


def test_header_present_on_error_responses(client: TestClient) -> None:
    response = client.get("/tasks/999")

    assert response.status_code == 404
    assert "X-Process-Time" in response.headers


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/health", 200),
        ("GET", "/tasks/999", 404),
        ("POST", "/tasks", 422),
        ("GET", "/no-such-route", 404),
    ],
)
def test_logs_method_path_status_and_time(
    client: TestClient, caplog: pytest.LogCaptureFixture, method: str, path: str, status: int
) -> None:
    with caplog.at_level(logging.INFO, logger="task_tracker_api.api"):
        client.request(method, path)

    messages = [r.getMessage() for r in caplog.records if r.name == "task_tracker_api.api"]
    assert len(messages) == 1
    match = LOG_PATTERN.match(messages[0])
    assert match is not None, messages[0]
    assert match.groups() == (method, path, str(status))
