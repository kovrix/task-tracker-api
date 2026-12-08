import asyncio
from datetime import UTC, datetime, timedelta

import jwt
from pwdlib import PasswordHash

from task_tracker_api.errors import InvalidCredentialsError
from task_tracker_api.models import MAX_ID
from task_tracker_api.settings import get_settings

password_hash = PasswordHash.recommended()

# Хеш неіснуючого пароля: перевірка проти нього займає стільки ж часу, як проти справжнього,
# тож за часом відповіді не можна відрізнити «користувача немає» від «пароль хибний»
DUMMY_HASH = password_hash.hash("dummy-password-for-timing-equalization")


async def hash_password(plain: str) -> str:
    """Argon2 навмисно повільний, тому виносимо з циклу подій у потік."""
    return await asyncio.to_thread(password_hash.hash, plain)


async def verify_password(plain: str, hashed: str) -> bool:
    return await asyncio.to_thread(password_hash.verify, plain, hashed)


async def verify_or_dummy(plain: str, hashed: str | None) -> bool:
    """Перевіряє пароль; якщо користувача немає (hashed is None), витрачає той самий час
    на перевірку проти DUMMY_HASH і повертає False."""
    if hashed is None:
        await verify_password(plain, DUMMY_HASH)
        return False
    return await verify_password(plain, hashed)


# Алгоритм задає сервер, а не токен: decode приймає лише його (захист від alg=none і підміни
# алгоритму). Ключ симетричний, тож і підписує, і перевіряє той самий jwt_secret.
JWT_ALGORITHM = "HS256"


def create_access_token(user_id: int, expires_delta: timedelta | None = None) -> str:
    """Підписаний JWT з мінімумом у payload: sub (id користувача), iat, exp.

    Нічого іншого (email, ролі, is_active) не кладемо: payload читає будь-хто, а токен
    не відкликається до exp.
    """
    settings = get_settings()
    if expires_delta is None:
        expires_delta = timedelta(minutes=settings.access_token_expire_minutes)
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),  # за специфікацією sub це рядок
        "iat": now,
        "exp": now + expires_delta,
    }
    return jwt.encode(payload, settings.jwt_secret.get_secret_value(), algorithm=JWT_ALGORITHM)  # pyright: ignore[reportUnknownMemberType]


def decode_access_token(token: str) -> int:
    """Перевіряє підпис, алгоритм, строк, наявність exp і sub; повертає id користувача.

    Будь-яка вада токена (зіпсований, чужий підпис, прострочений, без exp/sub, sub не число)
    стає InvalidCredentialsError без розкриття причини.
    """
    try:
        payload = jwt.decode(  # pyright: ignore[reportUnknownMemberType]
            token,
            get_settings().jwt_secret.get_secret_value(),
            algorithms=[JWT_ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
    except jwt.InvalidTokenError as exc:
        raise InvalidCredentialsError from exc

    sub = payload["sub"]  # PyJWT уже гарантує, що це рядок
    # Довжину перевіряємо ДО int(): рядок із тисяч цифр кидає ValueError (ліміт Python), а
    # значення поза int4 відхилив би вже Postgres помилкою драйвера, тобто 500.
    if not (sub.isascii() and sub.isdecimal() and len(sub) <= len(str(MAX_ID))):
        raise InvalidCredentialsError
    user_id = int(sub)
    if not 0 < user_id <= MAX_ID:
        raise InvalidCredentialsError
    return user_id
