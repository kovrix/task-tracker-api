import math


class AppError(Exception):
    """Базова помилка предметної області. Нічого не знає про HTTP."""


class NotFoundError(AppError):
    def __init__(self, entity: str, entity_id: int) -> None:
        self.entity = entity
        self.entity_id = entity_id
        super().__init__(f"{entity} {entity_id} not found")


class EmailAlreadyExistsError(AppError):
    def __init__(self, email: str) -> None:
        self.email = email
        super().__init__("Email already registered")


class InvalidCredentialsError(AppError):
    """Токен чи облікові дані недійсні. Причину (підпис, строк…) навмисно не розкриваємо."""

    def __init__(self) -> None:
        super().__init__("Invalid credentials")


class ForbiddenError(AppError):
    """Користувач автентифікований, але не має права на цю дію."""

    def __init__(self) -> None:
        super().__init__("Forbidden")


class RateLimitedError(AppError):
    """Перевищено обмеження частоти запитів. Через скільки секунд можна повторити: retry_after.

    Повідомлення навмисно загальне: не розкриває, який саме ліміт і за яким ключем спрацював.
    """

    def __init__(self, retry_after: float) -> None:
        # Retry-After у секундах цілим числом (RFC 9110); 0 означало б «повторюйте негайно»
        self.retry_after: int = max(1, math.ceil(retry_after))
        super().__init__("Too many requests")


class RateLimiterUnavailableError(AppError):
    """Сховище лічильників недоступне, а ендпоінт вимагає fail-closed. Це 503, не 500:
    збій тимчасовий і не з вини клієнта. Деталі (адреса Redis тощо) лише в лозі."""

    def __init__(self) -> None:
        super().__init__("Service temporarily unavailable")
