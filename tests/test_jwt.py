import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest

from task_tracker_api.errors import AppError, InvalidCredentialsError
from task_tracker_api.models import MAX_ID
from task_tracker_api.security import create_access_token, decode_access_token
from task_tracker_api.settings import get_settings


def secret() -> str:
    return get_settings().jwt_secret.get_secret_value()


def forge(payload: dict[str, Any], key: str | None = None, algorithm: str = "HS256") -> str:
    return jwt.encode(payload, secret() if key is None else key, algorithm=algorithm)  # pyright: ignore[reportUnknownMemberType]


def valid_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "sub": "42",
        "exp": datetime.now(UTC) + timedelta(minutes=5),
    }
    payload.update(overrides)
    return payload


def b64url(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_roundtrip_returns_user_id() -> None:
    assert decode_access_token(create_access_token(42)) == 42


def test_payload_is_minimal_and_has_no_secrets() -> None:
    token = create_access_token(42)

    payload = jwt.decode(token, options={"verify_signature": False})  # pyright: ignore[reportUnknownMemberType]

    assert set(payload) == {"sub", "iat", "exp"}
    assert payload["sub"] == "42"
    assert secret() not in token


def test_expiry_follows_settings() -> None:
    token = create_access_token(1)

    payload = jwt.decode(token, options={"verify_signature": False})  # pyright: ignore[reportUnknownMemberType]

    minutes = get_settings().access_token_expire_minutes
    assert payload["exp"] - payload["iat"] == minutes * 60


def test_expired_token_rejected() -> None:
    token = create_access_token(42, expires_delta=timedelta(seconds=-60))

    with pytest.raises(InvalidCredentialsError):
        decode_access_token(token)


def test_wrong_secret_rejected() -> None:
    token = forge(valid_payload(), key="another-secret-that-is-long-enough-123456")

    with pytest.raises(InvalidCredentialsError):
        decode_access_token(token)


def test_tampered_payload_rejected() -> None:
    header, _, signature = create_access_token(42).split(".")
    forged_payload = b64url({"sub": "1", "exp": 9_999_999_999})

    with pytest.raises(InvalidCredentialsError):
        decode_access_token(f"{header}.{forged_payload}.{signature}")


def test_alg_none_rejected() -> None:
    # токен без підпису: класична атака, якщо сервер довіряє полю alg
    token = f"{b64url({'alg': 'none', 'typ': 'JWT'})}.{b64url(valid_payload(exp=9_999_999_999))}."

    with pytest.raises(InvalidCredentialsError):
        decode_access_token(token)


# HS512 проти ключа 50 байт: PyJWT попереджає, але нам саме так і треба підписати токен
@pytest.mark.filterwarnings("ignore:The HMAC key is")
def test_other_algorithm_rejected_even_with_correct_secret() -> None:
    token = forge(valid_payload(), algorithm="HS512")

    with pytest.raises(InvalidCredentialsError):
        decode_access_token(token)


def test_missing_exp_rejected() -> None:
    with pytest.raises(InvalidCredentialsError):
        decode_access_token(forge({"sub": "42"}))


def test_missing_sub_rejected() -> None:
    payload = valid_payload()
    del payload["sub"]

    with pytest.raises(InvalidCredentialsError):
        decode_access_token(forge(payload))


@pytest.mark.parametrize(
    "sub",
    ["abc", "", "-1", "4.2", "٣", 42, None, "0", str(MAX_ID + 1), "9" * 30, "9" * 5000],
    ids=repr,
)
def test_bad_sub_rejected(sub: object) -> None:
    with pytest.raises(InvalidCredentialsError):
        decode_access_token(forge(valid_payload(sub=sub)))


@pytest.mark.parametrize("user_id", [1, MAX_ID])
def test_sub_range_boundaries_are_accepted(user_id: int) -> None:
    assert decode_access_token(forge(valid_payload(sub=str(user_id)))) == user_id


@pytest.mark.parametrize("token", ["", "garbage", "a.b.c", "a.b", "...", " "])
def test_garbage_rejected(token: str) -> None:
    with pytest.raises(InvalidCredentialsError):
        decode_access_token(token)


def test_error_is_app_error_without_leaking_reason() -> None:
    with pytest.raises(InvalidCredentialsError) as exc:
        decode_access_token(create_access_token(1, expires_delta=timedelta(seconds=-60)))

    assert isinstance(exc.value, AppError)
    assert str(exc.value) == "Invalid credentials"
    assert "expired" not in str(exc.value).lower()
