from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from task_tracker_api.api import app
from task_tracker_api.errors import AppError, RateLimitedError

PATH = "/_test/rate-limited"
FRONTEND = "http://localhost:5173"


@pytest.fixture
def limited_route() -> Iterator[None]:
    """Тимчасовий маршрут, що кидає помилку: справжнього обмежувача на ендпоінтах ще немає."""

    async def endpoint() -> None:
        raise RateLimitedError(41.2)

    before = len(app.router.routes)
    app.add_api_route(PATH, endpoint)
    yield
    del app.router.routes[before:]


def test_is_app_error_with_generic_message() -> None:
    exc = RateLimitedError(30)

    assert isinstance(exc, AppError)
    assert str(exc) == "Too many requests"  # не розкриває ліміт чи ключ


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(30, 30), (41.2, 42), (59.0, 59), (0.2, 1), (0, 1), (-5, 1)],
)
def test_retry_after_is_whole_seconds_rounded_up_and_at_least_one(
    seconds: float, expected: int
) -> None:
    # Округлення вгору: за менший час повтор усе одно впаде. 0 означало б «негайно»
    assert RateLimitedError(seconds).retry_after == expected


@pytest.mark.usefixtures("limited_route")
def test_handler_returns_429_with_retry_after() -> None:
    with TestClient(app) as client:
        response = client.get(PATH)

    assert response.status_code == 429
    assert response.json() == {"detail": "Too many requests"}
    assert response.headers["retry-after"] == "42"  # ціле число секунд, не 41.2


@pytest.mark.usefixtures("limited_route")
def test_frontend_can_read_retry_after_cross_origin() -> None:
    """Без expose_headers браузер приховав би Retry-After від скрипта на іншому origin."""
    with TestClient(app) as client:
        response = client.get(PATH, headers={"Origin": FRONTEND})

    assert response.status_code == 429
    assert response.headers["access-control-allow-origin"] == FRONTEND
    exposed = response.headers["access-control-expose-headers"]
    assert "Retry-After" in exposed
    assert "X-Process-Time" in exposed  # наявне не зникло
