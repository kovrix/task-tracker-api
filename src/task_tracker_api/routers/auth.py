from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.security import OAuth2PasswordRequestForm

from task_tracker_api.deps import (
    RATE_LIMITED_RESPONSE,
    UNAUTHORIZED_RESPONSE,
    UNAVAILABLE_RESPONSE,
    UserRepoDep,
    limit_login,
)
from task_tracker_api.errors import InvalidCredentialsError
from task_tracker_api.models import Token, normalize_email
from task_tracker_api.security import create_access_token, verify_or_dummy

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/token",
    response_model=Token,
    dependencies=[Depends(limit_login)],
    responses=UNAUTHORIZED_RESPONSE | RATE_LIMITED_RESPONSE | UNAVAILABLE_RESPONSE,
)
async def login(form: Annotated[OAuth2PasswordRequestForm, Depends()], repo: UserRepoDep) -> Token:
    """Логін за стандартною формою OAuth2 (поле username містить email)."""
    email = normalize_email(form.username)
    # Не email: такого користувача бути не може, до бази не йдемо. Далі йде той самий шлях,
    # що й для невідомого email (включно з dummy-перевіркою), тож відповідь не відрізняється
    user = await repo.get_by_email(email) if email is not None else None
    # verify_or_dummy: час відповіді однаковий, чи є такий користувач, чи ні
    password_ok = await verify_or_dummy(form.password, user.hashed_password if user else None)
    # Одна й та сама помилка для «немає користувача», «хибний пароль» і «неактивний»:
    # інакше відповідь підказувала б, які email зареєстровані
    if user is None or not password_ok or not user.is_active:
        raise InvalidCredentialsError
    return Token(access_token=create_access_token(user.id))
