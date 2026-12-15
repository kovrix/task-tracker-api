import pytest
from starlette.requests import Request

from task_tracker_api import deps
from task_tracker_api.settings import get_settings

PEER = "10.0.0.7"  # адреса TCP-з'єднання: у проді це проксі


def make_request(headers: dict[str, str], *, peer: str | None = PEER) -> Request:
    scope = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": (peer, 12345) if peer is not None else None,
    }
    return Request(scope)


def use_header(monkeypatch: pytest.MonkeyPatch, name: str | None) -> None:
    configured = get_settings().model_copy(update={"client_ip_header": name})
    monkeypatch.setattr(deps, "get_settings", lambda: configured)


def test_header_ignored_when_setting_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без налаштування заголовок можна підробити, тому його не читаємо взагалі."""
    use_header(monkeypatch, None)
    request = make_request({"cf-connecting-ip": "203.0.113.5", "x-forwarded-for": "198.51.100.9"})
    assert deps.client_ip(request) == PEER


def test_header_used_when_configured_and_present(monkeypatch: pytest.MonkeyPatch) -> None:
    use_header(monkeypatch, "cf-connecting-ip")
    request = make_request({"cf-connecting-ip": "203.0.113.5", "x-forwarded-for": "198.51.100.9"})
    assert deps.client_ip(request) == "203.0.113.5"


def test_falls_back_to_client_host_when_header_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    use_header(monkeypatch, "cf-connecting-ip")
    assert deps.client_ip(make_request({"x-forwarded-for": "198.51.100.9"})) == PEER


def test_header_name_is_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    use_header(monkeypatch, "CF-Connecting-IP")
    assert deps.client_ip(make_request({"cf-connecting-ip": "203.0.113.5"})) == "203.0.113.5"


def test_blank_header_falls_back_to_client_host(monkeypatch: pytest.MonkeyPatch) -> None:
    use_header(monkeypatch, "cf-connecting-ip")
    assert deps.client_ip(make_request({"cf-connecting-ip": "   "})) == PEER


def test_unknown_without_client_and_header(monkeypatch: pytest.MonkeyPatch) -> None:
    use_header(monkeypatch, "cf-connecting-ip")
    assert deps.client_ip(make_request({}, peer=None)) == "unknown"
