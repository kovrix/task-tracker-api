import pytest

from task_tracker_api import security
from task_tracker_api.security import hash_password, verify_or_dummy, verify_password

PASSWORD = "correct horse battery staple"


async def test_hash_differs_from_password_and_is_argon2() -> None:
    hashed = await hash_password(PASSWORD)

    assert hashed != PASSWORD
    assert hashed.startswith("$argon2")


async def test_same_password_gives_different_hashes() -> None:
    # у кожного хеша своя випадкова сіль
    assert await hash_password(PASSWORD) != await hash_password(PASSWORD)


async def test_verify_password() -> None:
    hashed = await hash_password(PASSWORD)

    assert await verify_password(PASSWORD, hashed) is True
    assert await verify_password("wrong password", hashed) is False


async def test_verify_or_dummy_with_real_hash() -> None:
    hashed = await hash_password(PASSWORD)

    assert await verify_or_dummy(PASSWORD, hashed) is True
    assert await verify_or_dummy("wrong password", hashed) is False


async def test_verify_or_dummy_without_hash_runs_dummy_check_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []
    real_verify = security.verify_password

    async def spy(plain: str, hashed: str) -> bool:
        calls.append((plain, hashed))
        return await real_verify(plain, hashed)

    monkeypatch.setattr(security, "verify_password", spy)

    assert await verify_or_dummy(PASSWORD, None) is False
    assert calls == [(PASSWORD, security.DUMMY_HASH)]


async def test_dummy_check_returns_false_even_for_dummy_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # навіть якщо перевірка проти DUMMY_HASH «пройшла», результат має бути False
    async def always_true(plain: str, hashed: str) -> bool:
        return True

    monkeypatch.setattr(security, "verify_password", always_true)

    assert await verify_or_dummy(PASSWORD, None) is False


async def test_hash_repr_does_not_contain_password() -> None:
    hashed = await hash_password(PASSWORD)

    assert PASSWORD not in repr(hashed)
    assert PASSWORD not in hashed
