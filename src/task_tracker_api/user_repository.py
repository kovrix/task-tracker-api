from typing import Protocol

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from task_tracker_api.db import UserRow
from task_tracker_api.errors import EmailAlreadyExistsError
from task_tracker_api.models import MAX_ID, UserInDB

EMAIL_UNIQUE_CONSTRAINT = "uq_users_email"


class UserRepository(Protocol):
    """Email приходить уже нормалізованим (UserCreate приводить його до нижнього регістру)."""

    async def get_by_email(self, email: str) -> UserInDB | None:
        """None, якщо користувача немає: це нормальна відповідь, а не помилка."""
        ...

    async def get_by_id(self, user_id: int) -> UserInDB | None:
        """None, якщо користувача немає (наприклад, видалений після видачі токена)."""
        ...

    async def list_users(self, *, limit: int = 50, offset: int = 0) -> list[UserInDB]:
        """Усі користувачі за зростанням id. Лише для адмінських ендпоінтів."""
        ...

    async def add(self, email: str, hashed_password: str) -> UserInDB:
        """Raises EmailAlreadyExistsError, якщо email зайнятий."""
        ...

    async def mark_welcome_email_sent(self, user_id: int) -> bool:
        """Фіксує, що вітальний лист надіслано. True, лише якщо мітку поставив САМЕ цей виклик;
        False, якщо вона вже стояла або користувача немає."""
        ...


def _violated_constraint(exc: IntegrityError) -> str | None:
    """Ім'я порушеного обмеження: SQLAlchemy огортає виняток asyncpg, що його містить."""
    driver_error: object = getattr(exc.orig, "__cause__", None)
    name: object = getattr(driver_error, "constraint_name", None)
    return name if isinstance(name, str) else None


class PostgresUserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_email(self, email: str) -> UserInDB | None:
        result = await self._session.execute(select(UserRow).where(UserRow.email == email))
        row = result.scalar_one_or_none()
        return None if row is None else UserInDB.model_validate(row, from_attributes=True)

    async def get_by_id(self, user_id: int) -> UserInDB | None:
        # id поза діапазоном колонки не може існувати; без цієї перевірки драйвер кинув би
        # виняток (int4 overflow) замість «користувача немає»
        if not 0 < user_id <= MAX_ID:
            return None
        row = await self._session.get(UserRow, user_id)
        return None if row is None else UserInDB.model_validate(row, from_attributes=True)

    async def list_users(self, *, limit: int = 50, offset: int = 0) -> list[UserInDB]:
        # ORDER BY обов'язковий: без нього OFFSET/LIMIT дають непередбачуваний порядок
        query = select(UserRow).order_by(UserRow.id).offset(offset).limit(limit)
        rows = (await self._session.execute(query)).scalars().all()
        return [UserInDB.model_validate(row, from_attributes=True) for row in rows]

    async def add(self, email: str, hashed_password: str) -> UserInDB:
        row = UserRow(email=email, hashed_password=hashed_password)
        try:
            # SAVEPOINT: невдалий INSERT відкочується сам, а сесія лишається придатною.
            # add() усередині блоку, щоб відкат прибрав невдалий рядок із сесії.
            # Попереднього SELECT немає навмисно: лише UNIQUE гарантує унікальність
            # при паралельних запитах.
            async with self._session.begin_nested():
                self._session.add(row)
                await self._session.flush()
        except IntegrityError as exc:
            if _violated_constraint(exc) == EMAIL_UNIQUE_CONSTRAINT:
                raise EmailAlreadyExistsError(email) from exc
            raise
        await self._session.refresh(row)
        return UserInDB.model_validate(row, from_attributes=True)

    async def mark_welcome_email_sent(self, user_id: int) -> bool:
        # Умова IS NULL в самому UPDATE: перевірка й запис одним атомарним запитом, без
        # «прочитати, потім записати». Паралельні виклики: мітку ставить рівно один.
        if not 0 < user_id <= MAX_ID:
            return False
        result = await self._session.execute(
            update(UserRow)
            .where(UserRow.id == user_id, UserRow.welcome_email_sent_at.is_(None))
            .values(welcome_email_sent_at=func.now())
            .returning(UserRow.id)
        )
        return result.scalar_one_or_none() is not None
