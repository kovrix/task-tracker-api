from functools import lru_cache
from typing import Annotated

from arq.connections import RedisSettings
from limits import parse_many
from limits.aio.storage import Storage as AsyncStorage
from limits.errors import ConfigurationError
from limits.storage import storage_from_string
from pydantic import AfterValidator, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _validate_rate_limit(value: str) -> str:
    """Рядок ліміту ("5/minute") перевіряється під час створення Settings, тобто на старті.

    parse_many, а не parse: parse("5/minute;10/hour") мовчки повертає лише перший ліміт і
    відкидає решту, тож хтось був би певен, що діють обидва. Вимагаємо рівно один і додатний:
    parse("0/minute") теж проходить, а такий ліміт не має сенсу.
    """
    limits = parse_many(value)  # ValueError, якщо рядок невалідний
    if len(limits) != 1:
        raise ValueError(f"очікується один ліміт, наприклад '5/minute', отримано {value!r}")
    if limits[0].amount <= 0:
        raise ValueError(f"ліміт має бути додатним: {value!r}")
    return value


def _validate_storage_uri(value: str) -> str:
    """Невідома схема чи відсутня бібліотека (redis) мають зупиняти старт, а не першу спробу.

    storage_from_string лише створює об'єкт сховища, мережевого з'єднання не відкриває.
    """
    try:
        storage = storage_from_string(value)
    except ConfigurationError as exc:
        raise ValueError(f"недійсний rate_limit_storage_uri {value!r}: {exc}") from exc
    if not isinstance(storage, AsyncStorage):
        # Обмежувач асинхронний: синхронне сховище (memory://) з ним не працює
        raise ValueError(f"потрібне асинхронне сховище (async+...): {value!r}")
    return value


def _validate_redis_dsn(value: str) -> str:
    """Недійсна адреса черги має зупиняти старт, а не першу реєстрацію (з'єднання не відкриває)."""
    try:
        RedisSettings.from_dsn(value)
    except Exception as exc:  # arq/redis-py кидають різні типи на різні дефекти адреси
        raise ValueError(f"недійсний queue_redis_url: {exc}") from exc
    return value


RateLimit = Annotated[str, AfterValidator(_validate_rate_limit)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # у .env лежать і змінні для docker compose (POSTGRES_*), які Settings не потрібні
        extra="ignore",
        # Значення за замовчуванням теж проходять валідатори: помилку в константі видно на старті
        validate_default=True,
    )

    database_url: SecretStr
    cors_origins: list[str] = ["http://localhost:5173"]
    log_level: str = "INFO"
    # Без значення за замовчуванням: застосунок не стартує без секрету. 32 символи: нижня межа
    # для HS256, коротший ключ підбирається офлайн
    jwt_secret: SecretStr = Field(min_length=32)
    access_token_expire_minutes: int = Field(default=30, gt=0)
    # Заголовок, з якого брати IP клієнта для лімітів (за проксі, що сам його виставляє, напр.
    # cf-connecting-ip). None: заголовки ігноруються, береться адреса TCP-з'єднання.
    client_ip_header: str | None = None

    # Сховище лічильників обмеження частоти. async+memory:// живе в пам'яті ОДНОГО процесу:
    # при кількох воркерах чи репліках кожен рахує окремо, і справжній ліміт стає в рази
    # вищим (5/minute × 4 воркери = до 20). Для продакшену з кількома воркерами потрібне
    # спільне сховище, наприклад async+redis://host:6379.
    rate_limit_storage_uri: Annotated[str, AfterValidator(_validate_storage_uri)] = (
        "async+memory://"
    )
    rate_limit_login: RateLimit = "5/minute"  # на пару (IP, email): підбір пароля одного акаунта
    rate_limit_login_ip: RateLimit = "20/minute"  # на IP загалом: spraying по багатьох email
    rate_limit_register: RateLimit = "3/minute"
    rate_limit_default: RateLimit = "60/minute"  # решта захищених ендпоінтів, на id користувача

    # Черга фонових задач (arq). Окрема база Redis (/1), а не /0 з лічильниками: очищення
    # однієї не зачіпає іншу. Воркер: uv run arq task_tracker_api.worker.WorkerSettings
    queue_redis_url: Annotated[str, AfterValidator(_validate_redis_dsn)] = (
        "redis://localhost:6379/1"
    )
    # ЛИШЕ для експериментів: фейковий поштовий клієнт кидає тимчасову помилку на перших N
    # спробах кожного листа (0 = ніколи). Показує ретраї воркера: наприклад, 2 дає два збої й
    # успіх на третій спробі.
    mail_fake_failures: int = Field(default=0, ge=0)

    def queue_redis_settings(self) -> RedisSettings:
        """Параметри Redis для arq з queue_redis_url. Єдине місце, де адреса розбирається:
        її беруть і lifespan API (пул для постановки), і воркер. Щоразу новий об'єкт."""
        return RedisSettings.from_dsn(self.queue_redis_url)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # pyright: ignore[reportCallIssue]
