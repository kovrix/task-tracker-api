"""Обмеження частоти запитів: ковзне вікно на спільному сховищі лічильників."""

import asyncio
import logging
import time
from dataclasses import dataclass
from functools import lru_cache

from limits import RateLimitItem, parse
from limits.aio.storage import Storage as AsyncStorage
from limits.aio.strategies import MovingWindowRateLimiter
from limits.errors import StorageError
from limits.storage import storage_from_string

from task_tracker_api.errors import RateLimitedError, RateLimiterUnavailableError
from task_tracker_api.settings import Settings, get_settings

logger = logging.getLogger(__name__)

# Скільки чекаємо відповіді сховища. Без власного таймауту «мовчазний» Redis (мережа губить
# пакети) підвісив би КОЖЕН запит із лімітом на системний таймаут з'єднання.
STORAGE_TIMEOUT_SECONDS = 1.0


@dataclass(frozen=True)
class RateLimits:
    """Розібрані ліміти. Рядки з Settings уже перевірені на старті."""

    login: RateLimitItem  # пара (IP, email)
    login_ip: RateLimitItem  # IP загалом
    register: RateLimitItem  # IP
    default: RateLimitItem  # id користувача

    @classmethod
    def from_settings(cls, settings: Settings) -> RateLimits:
        return cls(
            login=parse(settings.rate_limit_login),
            login_ip=parse(settings.rate_limit_login_ip),
            register=parse(settings.rate_limit_register),
            default=parse(settings.rate_limit_default),
        )


class RateLimiter:
    """Ковзне вікно, а не фіксоване: фіксоване пропускає подвійний сплеск на межі вікон."""

    def __init__(self, storage_uri: str, *, timeout: float = STORAGE_TIMEOUT_SECONDS) -> None:
        # wrap_exceptions: збої сховища (Redis недоступний) приходять як один тип StorageError,
        # а не як винятки конкретного клієнта (coredis), яких код не повинен знати
        storage = storage_from_string(storage_uri, wrap_exceptions=True)
        if not isinstance(storage, AsyncStorage):
            raise ValueError(f"потрібне асинхронне сховище (async+...): {storage_uri!r}")
        self._storage = storage
        self._strategy = MovingWindowRateLimiter(storage)
        self._timeout = timeout

    async def hit(self, limit: RateLimitItem, *key: str, fail_open: bool = False) -> None:
        """Враховує спробу; при перевищенні кидає RateLimitedError.

        Заблокована спроба вікно не продовжує: Retry-After не росте від наполегливості клієнта.

        Якщо сховище недоступне, рішення за fail_open (помилка завжди потрапляє в лог):
        - False (за замовчуванням, fail-closed): RateLimiterUnavailableError, тобто 503. Для
          ліміту, що є бар'єром безпеки (підбір паролів): краще відмовити, ніж лишити без захисту.
        - True (fail-open): запит пропускаємо. Для ліміту, що захищає доступність: недоступність
          допоміжного Redis не повинна класти весь сервіс.
        """
        try:
            async with asyncio.timeout(self._timeout):
                allowed = await self._strategy.hit(limit, *key)
        except (StorageError, TimeoutError) as exc:
            self._storage_failed(exc, limit, fail_open=fail_open)
            return
        if allowed:
            return
        raise RateLimitedError(await self._retry_after(limit, key))

    async def healthy(self) -> bool:
        """Відповідає чи сховище (PING для Redis; пам'ять завжди True). Для /health: збій
        не кидає виняток, а лише повертає False (причину пишемо в лог)."""
        try:
            async with asyncio.timeout(self._timeout):
                ok = await self._storage.check()
        except (StorageError, TimeoutError) as exc:
            logger.warning("Сховище лічильників не відповідає: %s", _describe(exc))
            return False
        if not ok:
            # check() бібліотеки сам ковтає збій з'єднання й повертає False, без винятку
            logger.warning("Сховище лічильників не відповідає: перевірка (PING) не пройшла")
        return ok

    async def _retry_after(self, limit: RateLimitItem, key: tuple[str, ...]) -> float:
        """Скільки лишилось до кінця вікна. Ліміт уже перевищено, тож збій на цьому кроці не
        повинен ні пропускати запит, ні давати 503: відповідаємо 429 із повним вікном."""
        try:
            async with asyncio.timeout(self._timeout):
                stats = await self._strategy.get_window_stats(limit, *key)
        except (StorageError, TimeoutError) as exc:
            logger.warning("Не вдалося дізнатися Retry-After: %s", _describe(exc))
            return limit.get_expiry()
        return stats.reset_time - time.time()

    def _storage_failed(self, exc: Exception, limit: RateLimitItem, *, fail_open: bool) -> None:
        # Без ключа в логах: він містить IP та хеш email. Тип ліміту й політики досить.
        logger.error(
            "Сховище лічильників недоступне (%s), ліміт %s: %s",
            _describe(exc),
            limit,
            "fail-open, запит пропущено" if fail_open else "fail-closed, запит відхилено",
        )
        if not fail_open:
            raise RateLimiterUnavailableError from exc


def _describe(exc: Exception) -> str:
    """Тип справжньої причини (а не обгортки): ConnectionError, TimeoutError…"""
    cause = exc.storage_error if isinstance(exc, StorageError) else exc
    return type(cause).__name__


@lru_cache
def get_rate_limiter() -> RateLimiter:
    return RateLimiter(get_settings().rate_limit_storage_uri)


@lru_cache
def get_rate_limits() -> RateLimits:
    return RateLimits.from_settings(get_settings())
