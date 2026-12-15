import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from task_tracker_api.settings import RateLimit, Settings, get_settings

URL = "postgresql+asyncpg://user:s3cret-pass@localhost:5432/db"
SECRET = "k" * 32  # рівно мінімальна довжина


def make_settings() -> Settings:
    # _env_file=None: не читати реальний .env
    return Settings(_env_file=None)  # pyright: ignore[reportCallIssue]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # conftest виставляє JWT_SECRET для решти тестів, тут починаємо з порожнього оточення
    for name in (
        "DATABASE_URL",
        "CORS_ORIGINS",
        "LOG_LEVEL",
        "JWT_SECRET",
        "ACCESS_TOKEN_EXPIRE_MINUTES",
        "RATE_LIMIT_STORAGE_URI",
        "RATE_LIMIT_LOGIN",
        "RATE_LIMIT_LOGIN_IP",
        "RATE_LIMIT_REGISTER",
        "RATE_LIMIT_DEFAULT",
        "QUEUE_REDIS_URL",
        "MAIL_FAKE_FAILURES",
        "CLIENT_IP_HEADER",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def required_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Мінімум, без якого Settings не створюється."""
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("JWT_SECRET", SECRET)


def test_missing_database_url_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", SECRET)

    with pytest.raises(ValidationError, match="database_url"):
        make_settings()


@pytest.mark.usefixtures("required_env")
def test_defaults() -> None:
    settings = make_settings()

    assert settings.cors_origins == ["http://localhost:5173"]
    assert settings.log_level == "INFO"
    assert settings.access_token_expire_minutes == 30


@pytest.mark.usefixtures("required_env")
def test_env_overrides_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    assert make_settings().log_level == "DEBUG"


@pytest.mark.usefixtures("required_env")
def test_cors_origins_parsed_from_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", '["https://a.example", "https://b.example"]')

    assert make_settings().cors_origins == ["https://a.example", "https://b.example"]


@pytest.mark.usefixtures("required_env")
def test_repr_hides_password_and_jwt_secret() -> None:
    settings = make_settings()

    assert "s3cret-pass" not in repr(settings)
    assert "s3cret-pass" not in str(settings)
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)
    assert settings.database_url.get_secret_value() == URL
    assert settings.jwt_secret.get_secret_value() == SECRET


def test_missing_jwt_secret_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", URL)

    with pytest.raises(ValidationError, match="jwt_secret"):
        make_settings()


def test_short_jwt_secret_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("JWT_SECRET", "k" * 31)

    with pytest.raises(ValidationError, match="jwt_secret"):
        make_settings()


def test_jwt_secret_of_minimum_length_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("JWT_SECRET", "k" * 32)

    assert len(make_settings().jwt_secret.get_secret_value()) == 32


@pytest.mark.usefixtures("required_env")
def test_token_expiry_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACCESS_TOKEN_EXPIRE_MINUTES", "5")

    assert make_settings().access_token_expire_minutes == 5


@pytest.mark.usefixtures("required_env")
@pytest.mark.parametrize("value", ["0", "-5"])
def test_token_expiry_must_be_positive(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("ACCESS_TOKEN_EXPIRE_MINUTES", value)

    with pytest.raises(ValidationError, match="access_token_expire_minutes"):
        make_settings()


# --- Обмеження частоти ---

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.usefixtures("required_env")
def test_rate_limit_defaults() -> None:
    settings = make_settings()

    assert settings.rate_limit_storage_uri == "async+memory://"
    assert settings.rate_limit_login == "5/minute"
    assert settings.rate_limit_login_ip == "20/minute"
    assert settings.rate_limit_register == "3/minute"
    assert settings.rate_limit_default == "60/minute"


@pytest.mark.usefixtures("required_env")
def test_rate_limits_come_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_LOGIN", "10 per 2 minutes")
    monkeypatch.setenv("RATE_LIMIT_LOGIN_IP", "50/hour")
    monkeypatch.setenv("RATE_LIMIT_REGISTER", "1/second")
    monkeypatch.setenv("RATE_LIMIT_DEFAULT", "1000/day")

    settings = make_settings()

    assert settings.rate_limit_login == "10 per 2 minutes"
    assert settings.rate_limit_login_ip == "50/hour"
    assert settings.rate_limit_register == "1/second"
    assert settings.rate_limit_default == "1000/day"


@pytest.mark.usefixtures("required_env")
@pytest.mark.parametrize(
    "name", ["RATE_LIMIT_LOGIN", "RATE_LIMIT_LOGIN_IP", "RATE_LIMIT_REGISTER", "RATE_LIMIT_DEFAULT"]
)
@pytest.mark.parametrize(
    "value",
    [
        "abc",  # не ліміт
        "",  # порожній
        "5",  # без періоду
        "5/fortnight",  # невідома одиниця
        "-1/minute",  # від'ємне
        "0/minute",  # parse приймає, але такий ліміт безглуздий
        "5/minute;100/hour",  # parse мовчки лишив би лише перший
        "5/minute, 100/hour",
    ],
    ids=repr,
)
def test_invalid_rate_limit_fails_settings(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError, match=name.lower()):
        make_settings()


@pytest.mark.usefixtures("required_env")
def test_sync_storage_uri_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # Обмежувач асинхронний: memory:// (синхронне) з ним не працює, потрібне async+memory://
    monkeypatch.setenv("RATE_LIMIT_STORAGE_URI", "memory://")

    with pytest.raises(ValidationError, match="асинхронне"):
        make_settings()


@pytest.mark.usefixtures("required_env")
def test_invalid_default_is_caught_too() -> None:
    """Помилка в самій константі за замовчуванням (опечатка) теж має падати на старті, а не
    при першому використанні: pydantic за замовчуванням дефолти не перевіряє."""

    class BrokenDefault(Settings):
        rate_limit_login: RateLimit = "5/minut"

    with pytest.raises(ValidationError, match="rate_limit_login"):
        BrokenDefault(_env_file=None)  # pyright: ignore[reportCallIssue]


@pytest.mark.usefixtures("required_env")
@pytest.mark.parametrize("uri", ["nosuch://x", "garbage", ""], ids=repr)
def test_invalid_storage_uri_fails_settings(monkeypatch: pytest.MonkeyPatch, uri: str) -> None:
    monkeypatch.setenv("RATE_LIMIT_STORAGE_URI", uri)

    with pytest.raises(ValidationError, match="rate_limit_storage_uri"):
        make_settings()


@pytest.mark.usefixtures("required_env")
def test_get_settings_fails_on_invalid_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_LOGIN", "nonsense")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError, match="rate_limit_login"):
            get_settings()
    finally:
        get_settings.cache_clear()  # не лишати в кеші ні помилку, ні налаштування цього тесту


def import_application(monkeypatch: pytest.MonkeyPatch) -> subprocess.CompletedProcess[str]:
    """Справжній старт у окремому процесі. Усе потрібне задаємо явно, без .env розробника."""
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("JWT_SECRET", SECRET)
    return subprocess.run(
        [sys.executable, "-c", "import task_tracker_api.api"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_application_imports_with_valid_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Контроль: без цього тест нижче міг би падати з будь-якої іншої причини."""
    result = import_application(monkeypatch)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", ["RATE_LIMIT_LOGIN", "RATE_LIMIT_REGISTER", "RATE_LIMIT_DEFAULT"])
def test_application_import_fails_on_invalid_limit(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "5/fortnight")

    result = import_application(monkeypatch)

    assert result.returncode != 0
    assert "ValidationError" in result.stderr
    assert name.lower() in result.stderr
    # Єдина причина падіння: лише ця помилка валідації
    assert "1 validation error" in result.stderr


# --- Черга задач і фейкова пошта ---


@pytest.mark.usefixtures("required_env")
def test_queue_defaults() -> None:
    settings = make_settings()

    # Окрема база (/1): очищення лічильників (/0) не зачіпає чергу
    assert settings.queue_redis_url == "redis://localhost:6379/1"
    assert settings.mail_fake_failures == 0


@pytest.mark.usefixtures("required_env")
def test_queue_url_and_fake_failures_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QUEUE_REDIS_URL", "redis://redis.internal:6380/3")
    monkeypatch.setenv("MAIL_FAKE_FAILURES", "2")

    settings = make_settings()

    assert settings.queue_redis_url == "redis://redis.internal:6380/3"
    assert settings.mail_fake_failures == 2


@pytest.mark.usefixtures("required_env")
@pytest.mark.parametrize("value", ["http://localhost:6379/1", "not a url", ""])
def test_invalid_queue_url_fails_at_startup(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("QUEUE_REDIS_URL", value)

    with pytest.raises(ValidationError, match="queue_redis_url"):
        make_settings()


@pytest.mark.usefixtures("required_env")
def test_negative_fake_failures_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAIL_FAKE_FAILURES", "-1")

    with pytest.raises(ValidationError, match="mail_fake_failures"):
        make_settings()
