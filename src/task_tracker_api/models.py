from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
)

# strip_whitespace обрізає пробіли ДО перевірки min_length: "   " стає "" і відхиляється
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Task(BaseModel):
    id: int
    title: str
    done: bool = False


class TaskCreate(BaseModel):
    title: Title


class TaskUpdate(BaseModel):
    title: Title | None = None
    done: bool | None = None

    @field_validator("title", "done")
    @classmethod
    def not_null(cls, v: object) -> object:
        if v is None:
            raise ValueError("cannot be null")
        return v


class Role(StrEnum):
    """Ролі користувача. Значення зберігаються в users.role (CHECK у базі будується з цього)."""

    USER = "user"
    ADMIN = "admin"


# Найбільший id, який вміщує колонка Integer (int4) у Postgres. Значення поза діапазоном
# драйвер відхиляє винятком (500), тож такі id не мають доходити до бази.
MAX_ID = 2**31 - 1

# Єдине правило нормалізації email для реєстрації й логіну: збережений email має збігатися
# з тим, що шукаємо. EmailStr відсіює сміття (зокрема NUL-байти, яких не приймає Postgres)
# і нормалізує лише домен; локальну частину приводимо самі, щоб A@x.com і a@x.com
# не були різними користувачами.
NormalizedEmail = Annotated[EmailStr, AfterValidator(str.lower)]


_email_adapter: TypeAdapter[str] = TypeAdapter(NormalizedEmail)


def normalize_email(value: str) -> str | None:
    """Той самий розбір email, що й при реєстрації. None, якщо це не email.

    Для логіну (сміття не має доходити до бази) і для ключів обмеження частоти.
    """
    try:
        return _email_adapter.validate_python(value)
    except ValidationError:
        return None


class UserCreate(BaseModel):
    """Вхід реєстрації. Пароль у відкритому вигляді живе лише тут (SecretStr ховає його в repr)."""

    email: NormalizedEmail
    password: Annotated[SecretStr, Field(min_length=8, max_length=128)]


class _UserFields(BaseModel):
    id: int
    email: EmailStr
    is_active: bool
    role: Role
    created_at: datetime


class User(_UserFields):
    """Те, що віддає API: без пароля й хеша."""


class UserInDB(_UserFields):
    """Внутрішнє представлення з хешем.

    Навмисно не нащадок User: екземпляр підкласу проходить model_validate як є, тож
    приведення UserInDB до User не відкинуло б хеш.
    """

    model_config = ConfigDict(from_attributes=True)

    hashed_password: str = Field(repr=False)
    # Внутрішнє: коли надіслано вітальний лист (None = ще ні). У User (відповідь API) цього нема
    welcome_email_sent_at: datetime | None = None


class Token(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"


class ErrorResponse(BaseModel):
    """Тіло помилки, яку повертають наші обробники: {"detail": "..."}."""

    detail: str
