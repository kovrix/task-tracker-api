"""Обмеження частоти запитів: ковзне вікно на спільному сховищі лічильників."""

import time
from dataclasses import dataclass
from functools import lru_cache

from limits import RateLimitItem, parse
from limits.aio.storage import Storage as AsyncStorage
from limits.aio.strategies import MovingWindowRateLimiter
from limits.storage import storage_from_string

from task_tracker_api.errors import RateLimitedError
from task_tracker_api.settings import Settings, get_settings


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

    def __init__(self, storage_uri: str) -> None:
        storage = storage_from_string(storage_uri)
        if not isinstance(storage, AsyncStorage):
            raise ValueError(f"потрібне асинхронне сховище (async+...): {storage_uri!r}")
        self._strategy = MovingWindowRateLimiter(storage)

    async def hit(self, limit: RateLimitItem, *key: str) -> None:
        """Враховує спробу; при перевищенні кидає RateLimitedError.

        Заблокована спроба вікно не продовжує: Retry-After не росте від наполегливості клієнта.
        """
        if await self._strategy.hit(limit, *key):
            return
        stats = await self._strategy.get_window_stats(limit, *key)
        raise RateLimitedError(stats.reset_time - time.time())


@lru_cache
def get_rate_limiter() -> RateLimiter:
    return RateLimiter(get_settings().rate_limit_storage_uri)


@lru_cache
def get_rate_limits() -> RateLimits:
    return RateLimits.from_settings(get_settings())
