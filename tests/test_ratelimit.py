import pytest
from fake_clock import FakeClock
from limits import parse

from task_tracker_api.errors import RateLimitedError
from task_tracker_api.ratelimit import RateLimiter, RateLimits, get_rate_limiter
from task_tracker_api.settings import Settings


@pytest.fixture
def limiter(limiter_storage_uri: str, request: pytest.FixtureRequest) -> RateLimiter:
    """Свіже порожнє сховище на тест: пам'ять і Redis. Тести, що просять fake_clock,
    йдуть лише на пам'ять (див. pytest_generate_tests); годинник підміняємо до створення."""
    if "fake_clock" in request.fixturenames:
        request.getfixturevalue("fake_clock")
    return RateLimiter(limiter_storage_uri)


@pytest.mark.parametrize("attempts", [1, 3, 10])
async def test_attempt_after_n_is_blocked_with_exact_retry_after(
    limiter: RateLimiter, attempts: int
) -> None:
    limit = parse(f"{attempts}/minute")
    for _ in range(attempts):
        await limiter.hit(limit, "k")

    with pytest.raises(RateLimitedError) as exc:
        await limiter.hit(limit, "k")

    # Усі спроби в один момент, тож чекати рівно довжину вікна: це точно, а не «близько»
    assert exc.value.retry_after == 60


async def test_keys_are_independent(limiter: RateLimiter) -> None:
    limit = parse("1/minute")
    await limiter.hit(limit, "login", "ip", "1.1.1.1")

    await limiter.hit(limit, "login", "ip", "2.2.2.2")  # інший ключ: не заблоковано
    with pytest.raises(RateLimitedError):
        await limiter.hit(limit, "login", "ip", "1.1.1.1")


async def test_key_parts_do_not_collide(limiter: RateLimiter) -> None:
    limit = parse("1/minute")
    await limiter.hit(limit, "login", "ip", "x")

    # Той самий хвіст під іншим префіксом: окремий лічильник
    await limiter.hit(limit, "register", "ip", "x")


async def test_blocked_attempts_do_not_extend_the_window(
    limiter: RateLimiter, fake_clock: FakeClock
) -> None:
    limit = parse("1/minute")
    await limiter.hit(limit, "k")

    waits: list[int] = []
    for _ in range(3):
        fake_clock.advance(10)
        with pytest.raises(RateLimitedError) as exc:
            await limiter.hit(limit, "k")
        waits.append(exc.value.retry_after)

    # Наполегливість не збільшує очікування: воно лише зменшується з плином часу
    assert waits == [50, 40, 30]


async def test_window_recovers_after_expiry_without_sleeping(
    limiter: RateLimiter, fake_clock: FakeClock
) -> None:
    limit = parse("3/minute")
    for _ in range(3):
        await limiter.hit(limit, "k")
    with pytest.raises(RateLimitedError):
        await limiter.hit(limit, "k")

    fake_clock.advance(59.9)
    with pytest.raises(RateLimitedError) as still:
        await limiter.hit(limit, "k")
    assert still.value.retry_after == 1  # 0.1 с, округлено вгору

    fake_clock.advance(0.2)  # разом 60.1 с: вікно сплинуло
    await limiter.hit(limit, "k")


async def test_window_slides_instead_of_resetting_all_at_once(
    limiter: RateLimiter, fake_clock: FakeClock
) -> None:
    """Ковзне вікно: слот звільняється через 60 с після КОЖНОЇ спроби окремо.

    Фіксоване вікно скинуло б усе разом і пропустило б подвійний сплеск на межі.
    """
    limit = parse("2/minute")
    await limiter.hit(limit, "k")  # t = 0
    fake_clock.advance(30)
    await limiter.hit(limit, "k")  # t = 30
    fake_clock.advance(10)
    with pytest.raises(RateLimitedError) as full:  # t = 40: перший слот звільниться о t = 60
        await limiter.hit(limit, "k")
    assert full.value.retry_after == 20

    fake_clock.advance(20.1)  # t = 60.1: перша спроба випала з вікна, друга ще тримає слот
    await limiter.hit(limit, "k")
    with pytest.raises(RateLimitedError) as again:
        await limiter.hit(limit, "k")
    assert again.value.retry_after == 30  # друга спроба (t = 30) випаде о t = 90

    fake_clock.advance(30)  # t = 90.1
    await limiter.hit(limit, "k")


def test_synchronous_storage_is_rejected() -> None:
    with pytest.raises(ValueError, match="асинхронне"):
        RateLimiter("memory://")


def test_limits_are_parsed_from_settings() -> None:
    settings = Settings(  # pyright: ignore[reportCallIssue]
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url="postgresql+asyncpg://u:p@localhost/db",  # pyright: ignore[reportArgumentType]
        jwt_secret="k" * 32,  # pyright: ignore[reportArgumentType]
        rate_limit_login="7/minute",
        rate_limit_login_ip="70/minute",
        rate_limit_register="2/hour",
        rate_limit_default="9/second",
    )

    limits = RateLimits.from_settings(settings)

    assert (limits.login.amount, limits.login.get_expiry()) == (7, 60)
    assert (limits.login_ip.amount, limits.login_ip.get_expiry()) == (70, 60)
    assert (limits.register.amount, limits.register.get_expiry()) == (2, 3600)
    assert (limits.default.amount, limits.default.get_expiry()) == (9, 1)


def test_limiter_is_a_process_wide_singleton() -> None:
    # Один лічильник на процес: інакше кожен запит мав би свіжий і ліміт ніколи б не спрацював
    assert get_rate_limiter() is get_rate_limiter()


@pytest.mark.parametrize("run", [1, 2])
async def test_global_limiter_state_does_not_leak_between_tests(run: int) -> None:
    """Обидва прогони б'ють у той самий ключ із лімітом 1/хв. Якщо між тестами сховище не
    скидається, другий прогін упаде на RateLimitedError. Порядок виконання неважливий."""
    await get_rate_limiter().hit(parse("1/minute"), "leak-check")
