"""Ліміти на справжньому стеку: логін (IP + email), реєстрація (IP), решта (id користувача).

Кожен тест викликає rate_limit_config(...) з тісними лімітами й свіжим сховищем. Користувачів і
токени готуємо ДО цього виклику, щоб підготовка не споживала тісні ліміти.
"""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fake_clock import FakeClock
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from task_tracker_api import user_repository
from task_tracker_api.ratelimit import RateLimiter
from task_tracker_api.routers import auth as auth_router
from task_tracker_api.routers import users as users_router
from task_tracker_api.user_repository import PostgresUserRepository

AuthHeaders = Callable[[str], Awaitable[dict[str, str]]]
RateLimitConfig = Callable[..., None]
ClientFrom = Callable[[str], AsyncClient]
SessionFactory = async_sessionmaker[AsyncSession]

PASSWORD = "correct horse battery"
IP_A = "10.0.0.1"
IP_B = "10.0.0.2"


async def register(client: AsyncClient, email: str) -> Response:
    return await client.post("/users", json={"email": email, "password": PASSWORD})


async def login(client: AsyncClient, username: str, password: str = PASSWORD) -> Response:
    return await client.post("/auth/token", data={"username": username, "password": password})


def assert_rate_limited(response: Response, *, max_wait: int = 60) -> None:
    assert response.status_code == 429
    assert response.json() == {"detail": "Too many requests"}
    assert 1 <= int(response.headers["retry-after"]) <= max_wait


# --- Реєстрація: за IP ---


async def test_register_is_limited_per_ip(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig
) -> None:
    rate_limit_config(register="2/minute")
    async with client_from(IP_A) as client:
        assert (await register(client, "u1@example.com")).status_code == 201
        assert (await register(client, "u2@example.com")).status_code == 201

        assert_rate_limited(await register(client, "u3@example.com"))
        assert_rate_limited(await register(client, "u4@example.com"))


async def test_register_limit_does_not_affect_other_ips(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig
) -> None:
    rate_limit_config(register="1/minute")
    async with client_from(IP_A) as a, client_from(IP_B) as b:
        assert (await register(a, "u1@example.com")).status_code == 201
        assert_rate_limited(await register(a, "u2@example.com"))

        assert (await register(b, "u3@example.com")).status_code == 201


async def test_register_limit_hits_before_hashing_and_saving(
    client_from: ClientFrom,
    rate_limit_config: RateLimitConfig,
    patched_session_local: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Підкріплення: заблокований запит не доходить до Argon2 і до запису в базу."""
    hashed: list[str] = []
    original = users_router.hash_password

    async def spy(plain: str) -> str:
        hashed.append(plain)
        return await original(plain)

    monkeypatch.setattr(users_router, "hash_password", spy)
    rate_limit_config(register="2/minute")
    async with client_from(IP_A) as client:
        await register(client, "u1@example.com")
        await register(client, "u2@example.com")
        assert len(hashed) == 2

        assert_rate_limited(await register(client, "u3@example.com"))

    assert len(hashed) == 2  # третій запит Argon2 не запускав
    async with patched_session_local() as session:
        assert await PostgresUserRepository(session).get_by_email("u3@example.com") is None


# --- Логін: пара (IP, email) суворіше, IP загалом м'якше ---


async def test_login_pair_limit_blocks_even_the_correct_password(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig
) -> None:
    async with client_from(IP_A) as client:
        await register(client, "alice@example.com")
        rate_limit_config(login="3/minute", login_ip="100/minute")
        for _ in range(3):
            assert (await login(client, "alice@example.com", "wrong")).status_code == 401

        # Після межі відхиляється навіть правильний пароль: підбір далі безглуздий
        assert_rate_limited(await login(client, "alice@example.com"))


async def test_pair_limit_does_not_lock_the_account_for_other_ips(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig
) -> None:
    """Чужий IP не може заблокувати Алісу: ключ містить і адресу того, хто стукає."""
    async with client_from(IP_A) as attacker, client_from(IP_B) as alice:
        await register(alice, "alice@example.com")
        rate_limit_config(login="3/minute", login_ip="100/minute")
        for _ in range(3):
            await login(attacker, "alice@example.com", "wrong")
        assert_rate_limited(await login(attacker, "alice@example.com"))

        assert (await login(alice, "alice@example.com")).status_code == 200


async def test_login_pair_key_is_case_insensitive(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig
) -> None:
    async with client_from(IP_A) as client:
        await register(client, "alice@example.com")
        rate_limit_config(login="3/minute", login_ip="100/minute")
        for username in ("ALICE@example.com", "alice@example.com", "Alice@EXAMPLE.com"):
            await login(client, username, "wrong")

        assert_rate_limited(await login(client, "aLiCe@example.COM"))


async def test_login_ip_limit_stops_password_spraying(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig
) -> None:
    """Один пароль проти багатьох email: кожна пара під лімітом, але IP загалом ні."""
    rate_limit_config(login="3/minute", login_ip="5/minute")
    async with client_from(IP_A) as client:
        for i in range(5):
            assert (await login(client, f"victim{i}@example.com", "Password123")).status_code == 401

        assert_rate_limited(await login(client, "victim5@example.com", "Password123"))


async def test_blocked_ip_does_not_create_pair_keys_for_every_new_email(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Заблокований IP не доходить до лічильників пар.

    Інакше кожен новий email створював би ще один ключ у сховищі (у Redis це реальні ключі й
    навантаження). Дивимось, які ключі передають у публічний hit(): це і є ключі сховища, тож
    розкривати внутрішню будову RateLimiter не потрібно.
    """
    hits: list[tuple[str, ...]] = []
    original = RateLimiter.hit

    async def spy(self: RateLimiter, limit: Any, *key: str) -> None:
        hits.append(key)
        await original(self, limit, *key)

    monkeypatch.setattr(RateLimiter, "hit", spy)
    rate_limit_config(login="3/minute", login_ip="20/minute")
    async with client_from(IP_A) as client:
        for i in range(300):
            await login(client, f"user{i}@example.com", "x")

    pair_keys = {key for key in hits if key[:2] == ("login", "pair")}
    ip_hits = [key for key in hits if key[:2] == ("login", "ip")]
    assert len(ip_hits) == 300  # кожна спроба врахована за IP
    assert len(pair_keys) == 20  # пари створені лише для спроб, що пройшли ліміт IP


async def test_ip_rejection_does_not_burn_the_pair_budget(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig, fake_clock: FakeClock
) -> None:
    """Запит, відхилений за IP, не витрачає ліміт пари цього email."""
    rate_limit_config(login="1/minute", login_ip="2/10seconds")
    async with client_from(IP_A) as client:
        assert (await login(client, "a@example.com")).status_code == 401
        assert (await login(client, "b@example.com")).status_code == 401
        assert_rate_limited(await login(client, "c@example.com"), max_wait=10)  # IP вичерпано

        fake_clock.advance(11)  # вікно IP (10 с) спливло, вікно пари (60 с) ще ні

        # Пара c@ жодного разу не обслуговувалась, тож її бюджет цілий
        assert (await login(client, "c@example.com")).status_code == 401


async def test_pair_rejections_still_count_towards_the_ip(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig
) -> None:
    """Лічимо кожну спробу: відхилені лімітом пари теж ідуть у лічильник IP."""
    rate_limit_config(login="1/minute", login_ip="3/minute")
    async with client_from(IP_A) as client:
        assert (await login(client, "a@example.com")).status_code == 401
        assert_rate_limited(await login(client, "a@example.com"))  # відхилено парою
        assert_rate_limited(await login(client, "a@example.com"))  # відхилено парою

        # IP вже має три спроби, хоча пара блокувала дві з них
        assert_rate_limited(await login(client, "b@example.com"))


async def test_login_limit_is_identical_for_known_and_unknown_email(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig
) -> None:
    """Ліміт не розкриває, чи існує email."""
    async with client_from(IP_A) as one, client_from(IP_B) as two:
        await register(one, "alice@example.com")
        rate_limit_config(login="3/minute", login_ip="100/minute")
        for _ in range(3):
            await login(one, "alice@example.com", "wrong")
            await login(two, "ghost@example.com", "wrong")

        known = await login(one, "alice@example.com")
        unknown = await login(two, "ghost@example.com")

    assert_rate_limited(known)
    assert_rate_limited(unknown)
    assert known.json() == unknown.json()


async def test_login_limit_hits_before_password_check(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Підкріплення: заблокований запит не доходить до перевірки пароля (Argon2)."""
    verified: list[str | None] = []
    original = auth_router.verify_or_dummy

    async def spy(plain: str, hashed: str | None) -> bool:
        verified.append(hashed)
        return await original(plain, hashed)

    async with client_from(IP_A) as client:
        await register(client, "alice@example.com")
        monkeypatch.setattr(auth_router, "verify_or_dummy", spy)
        rate_limit_config(login="3/minute", login_ip="100/minute")
        for _ in range(3):
            await login(client, "alice@example.com", "wrong")
        assert len(verified) == 3

        assert_rate_limited(await login(client, "alice@example.com"))

    assert len(verified) == 3  # Argon2 не запускався


@pytest.mark.parametrize("username", ["a\x00b@x.com", "not-an-email", "x" * 300])
async def test_login_limit_covers_malformed_usernames_without_crashing(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig, username: str
) -> None:
    rate_limit_config(login="3/minute", login_ip="100/minute")
    async with client_from(IP_A) as client:
        for _ in range(3):
            assert (await login(client, username)).status_code == 401

        assert_rate_limited(await login(client, username))


async def test_login_retry_after_counts_down_and_window_recovers(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig, fake_clock: FakeClock
) -> None:
    rate_limit_config(login="3/minute", login_ip="100/minute")
    async with client_from(IP_A) as client:
        for _ in range(3):
            assert (await login(client, "ghost@example.com")).status_code == 401

        blocked = await login(client, "ghost@example.com")
        assert_rate_limited(blocked)
        assert blocked.headers["retry-after"] == "60"  # усі спроби в один момент

        fake_clock.advance(20)
        assert (await login(client, "ghost@example.com")).headers["retry-after"] == "40"

        fake_clock.advance(39.9)  # t = 59.9: лишилося 0.1 с, округлено вгору
        assert (await login(client, "ghost@example.com")).headers["retry-after"] == "1"

        fake_clock.advance(0.2)  # t = 60.1: вікно сплинуло, знову 401, а не 429
        assert (await login(client, "ghost@example.com")).status_code == 401


async def test_correct_password_works_again_after_the_window(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig, fake_clock: FakeClock
) -> None:
    async with client_from(IP_A) as client:
        await register(client, "alice@example.com")
        rate_limit_config(login="3/minute", login_ip="100/minute")
        for _ in range(3):
            await login(client, "alice@example.com", "wrong")
        assert_rate_limited(await login(client, "alice@example.com"))

        fake_clock.advance(61)

        assert (await login(client, "alice@example.com")).status_code == 200


@pytest.mark.parametrize(
    "variants",
    [
        ["alice@example.com", "ALICE@EXAMPLE.COM", "Alice@Example.com"],
        ["alice@example.com", " alice@example.com", "alice@example.com "],
        ["Alice@Example.COM", "  ALICE@example.com  ", "alice@EXAMPLE.com"],
        # Не email: запасний ключ теж нормалізується, інакше пробілами обходять ліміт на пару
        ["not-an-email", " not-an-email", "NOT-AN-EMAIL  "],
    ],
    ids=["case", "padding", "mixed", "garbage"],
)
async def test_pair_key_ignores_case_and_surrounding_spaces(
    client_from: ClientFrom, rate_limit_config: RateLimitConfig, variants: list[str]
) -> None:
    """Різні написання одного email не дають обійти ліміт на пару: вони в одному кошику."""
    rate_limit_config(login="3/minute", login_ip="100/minute")
    async with client_from(IP_A) as client:
        for username in variants:
            assert (await login(client, username, "wrong")).status_code == 401

        # Четверта спроба з іншим написанням того самого значення: усі в одному кошику
        assert_rate_limited(await login(client, variants[0], "wrong"))


# --- Решта захищених ендпоінтів: за id користувача, ДО запиту в базу ---


async def test_user_limit_applies_to_protected_endpoints(
    pg_client: AsyncClient, auth_headers: AuthHeaders, rate_limit_config: RateLimitConfig
) -> None:
    alice = await auth_headers("alice@example.com")
    rate_limit_config(default="4/minute")

    for _ in range(4):
        assert (await pg_client.get("/users/me", headers=alice)).status_code == 200

    assert_rate_limited(await pg_client.get("/users/me", headers=alice))


async def test_user_budget_returns_after_the_window(
    pg_client: AsyncClient,
    auth_headers: AuthHeaders,
    rate_limit_config: RateLimitConfig,
    fake_clock: FakeClock,
) -> None:
    alice = await auth_headers("alice@example.com")
    rate_limit_config(default="2/minute")
    await pg_client.get("/users/me", headers=alice)
    await pg_client.get("/users/me", headers=alice)
    blocked = await pg_client.get("/users/me", headers=alice)
    assert_rate_limited(blocked)
    assert blocked.headers["retry-after"] == "60"

    fake_clock.advance(60.1)

    assert (await pg_client.get("/users/me", headers=alice)).status_code == 200


async def test_user_bucket_is_shared_across_all_protected_routes(
    pg_client: AsyncClient,
    auth_headers: AuthHeaders,
    rate_limit_config: RateLimitConfig,
    patched_session_local: SessionFactory,
) -> None:
    alice = await auth_headers("alice@example.com")
    rate_limit_config(default="4/minute")

    assert (await pg_client.get("/users/me", headers=alice)).status_code == 200
    assert (await pg_client.get("/users/me", headers=alice)).status_code == 200
    assert (await pg_client.get("/tasks", headers=alice)).status_code == 200
    assert (await pg_client.post("/tasks", json={"title": "t"}, headers=alice)).status_code == 201

    # Бюджет вичерпано спільний: кожен захищений маршрут відповідає 429
    for method, path in [
        ("GET", "/tasks"),
        ("GET", "/tasks/1"),
        ("PATCH", "/tasks/1"),
        ("DELETE", "/tasks/1"),
        ("GET", "/users/me"),
    ]:
        body: dict[str, Any] | None = {"done": True} if method == "PATCH" else None
        response = await pg_client.request(method, path, headers=alice, json=body)
        assert_rate_limited(response)
    # Не-адмін на адмінський маршрут: ліміт стоїть раніше за перевірку ролі (429, а не 403)
    assert_rate_limited(await pg_client.get("/admin/users", headers=alice))


async def test_user_limit_is_per_user(
    pg_client: AsyncClient, auth_headers: AuthHeaders, rate_limit_config: RateLimitConfig
) -> None:
    alice = await auth_headers("alice@example.com")
    bob = await auth_headers("bob@example.com")
    rate_limit_config(default="2/minute")
    await pg_client.get("/users/me", headers=alice)
    await pg_client.get("/users/me", headers=alice)
    assert_rate_limited(await pg_client.get("/users/me", headers=alice))

    assert (await pg_client.get("/users/me", headers=bob)).status_code == 200


async def test_user_limit_follows_the_user_not_the_ip(
    pg_client: AsyncClient,
    auth_headers: AuthHeaders,
    rate_limit_config: RateLimitConfig,
    client_from: ClientFrom,
) -> None:
    alice = await auth_headers("alice@example.com")
    rate_limit_config(default="3/minute")
    async with client_from(IP_A) as a, client_from(IP_B) as b:
        assert (await a.get("/users/me", headers=alice)).status_code == 200
        assert (await b.get("/users/me", headers=alice)).status_code == 200
        assert (await a.get("/users/me", headers=alice)).status_code == 200

        assert_rate_limited(await b.get("/users/me", headers=alice))


async def test_user_limit_hits_before_the_database_lookup(
    pg_client: AsyncClient,
    auth_headers: AuthHeaders,
    rate_limit_config: RateLimitConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Підкріплення: потік дійсних токенів після межі не б'є по базі."""
    alice = await auth_headers("alice@example.com")
    lookups: list[int] = []
    original = user_repository.PostgresUserRepository.get_by_id

    async def spy(self: PostgresUserRepository, user_id: int) -> Any:
        lookups.append(user_id)
        return await original(self, user_id)

    monkeypatch.setattr(user_repository.PostgresUserRepository, "get_by_id", spy)
    rate_limit_config(default="2/minute")
    await pg_client.get("/users/me", headers=alice)
    await pg_client.get("/users/me", headers=alice)
    assert len(lookups) == 2

    for _ in range(5):
        assert_rate_limited(await pg_client.get("/users/me", headers=alice))

    assert len(lookups) == 2  # заблоковані запити в базу не ходили


async def test_unauthenticated_requests_do_not_consume_the_user_budget(
    pg_client: AsyncClient, auth_headers: AuthHeaders, rate_limit_config: RateLimitConfig
) -> None:
    alice = await auth_headers("alice@example.com")
    rate_limit_config(default="2/minute")

    for _ in range(10):  # без токена і з недійсним: це 401 без дорогої роботи
        assert (await pg_client.get("/users/me")).status_code == 401
        bad = {"Authorization": "Bearer garbage"}
        assert (await pg_client.get("/users/me", headers=bad)).status_code == 401

    assert (await pg_client.get("/users/me", headers=alice)).status_code == 200
    assert (await pg_client.get("/users/me", headers=alice)).status_code == 200
    assert_rate_limited(await pg_client.get("/users/me", headers=alice))
