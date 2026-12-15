import hashlib
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession

from task_tracker_api.db import get_session
from task_tracker_api.errors import ForbiddenError, InvalidCredentialsError
from task_tracker_api.health import Probe, check_postgres
from task_tracker_api.jobs import TaskQueue, get_task_queue
from task_tracker_api.models import ErrorResponse, Role, User, normalize_email
from task_tracker_api.ratelimit import RateLimiter, RateLimits, get_rate_limiter, get_rate_limits
from task_tracker_api.security import decode_access_token
from task_tracker_api.settings import get_settings
from task_tracker_api.user_repository import PostgresUserRepository, UserRepository

# Єдине місце, де оголошено залежність від сесії. Усі роутери беруть SessionDep звідси:
# голий Depends(get_session) втратить scope="function" і гарантію нижче.
#
# scope="function": код get_session після yield (commit/rollback) виконується ДО відправки
# відповіді. З типовим "request" клієнт міг би отримати 201 раніше, ніж зафіксовано запис,
# а помилка коміту не змогла б змінити відповідь на 500.
SessionDep = Annotated[AsyncSession, Depends(get_session, scope="function")]


async def get_user_repository(session: SessionDep) -> UserRepository:
    return PostgresUserRepository(session)


UserRepoDep = Annotated[UserRepository, Depends(get_user_repository)]

# Для параметра responses ендпоінтів: без цього 401 лишається «Undocumented» у Swagger
UNAUTHORIZED_RESPONSE: dict[int | str, dict[str, object]] = {
    401: {
        "model": ErrorResponse,
        "description": "Недійсні облікові дані або токен. Відповідь має WWW-Authenticate: Bearer.",
    }
}

RATE_LIMITED_RESPONSE: dict[int | str, dict[str, object]] = {
    429: {
        "model": ErrorResponse,
        "description": "Перевищено ліміт запитів. Повторіть через Retry-After секунд.",
        "headers": {
            "Retry-After": {
                "description": "Через скільки секунд можна повторити запит",
                "schema": {"type": "integer", "minimum": 1},
            }
        },
    }
}

# Лише для ендпоінтів із fail-closed (логін, реєстрація): сховище лічильників недоступне
UNAVAILABLE_RESPONSE: dict[int | str, dict[str, object]] = {
    503: {
        "model": ErrorResponse,
        "description": "Тимчасово недоступний захист від перебору (збій сховища лічильників).",
    }
}

FORBIDDEN_RESPONSE: dict[int | str, dict[str, object]] = {
    403: {"model": ErrorResponse, "description": "Недостатньо прав (потрібна роль admin)."}
}

LimiterDep = Annotated[RateLimiter, Depends(get_rate_limiter)]
LimitsDep = Annotated[RateLimits, Depends(get_rate_limits)]
TaskQueueDep = Annotated[TaskQueue, Depends(get_task_queue)]


def get_postgres_probe() -> Probe:
    """Проба Postgres для /health. Залежністю, щоб тести без бази підміняли її."""
    return check_postgres


PostgresProbeDep = Annotated[Probe, Depends(get_postgres_probe)]


def client_ip(request: Request) -> str:
    """Адреса клієнта для ключів лімітера.

    За замовчуванням це `request.client.host`. За проксі там адреса самого проксі, тож ліміт
    рахується на всіх клієнтів разом. Заголовки на кшталт X-Forwarded-For за замовчуванням
    ігноруються: клієнт підробляє їх довільно й обійшов би ліміт.

    Якщо задано `CLIENT_IP_HEADER` (наприклад, `cf-connecting-ip`), береться значення цього
    заголовка, а коли його немає чи воно порожнє, повертається `request.client.host`.
    Вмикайте це лише тоді, коли ВСІ запити проходять через проксі, який сам виставляє цей
    заголовок і перезаписує присланий клієнтом. Інакше клієнт підставить будь-яку адресу.
    Значення береться як є, без розбору списку через кому: для заголовків зі списком
    (X-Forwarded-For) воно не підходить.
    """
    header = get_settings().client_ip_header
    if header is not None:
        value = request.headers.get(header, "").strip()
        if value:
            return value
    return request.client.host if request.client else "unknown"


def _digest(value: str) -> str:
    """Ключ у сховищі лічильників: обмежена довжина, чужі email не лежать там відкритим текстом."""
    return hashlib.sha256(value.encode()).hexdigest()


async def limit_register(request: Request, limiter: LimiterDep, limits: LimitsDep) -> None:
    """Реєстрація: за IP. Залежність виконується ДО тіла ендпоінта, тобто до хешування пароля."""
    await limiter.hit(limits.register, "register", client_ip(request))  # fail-closed


async def limit_login(
    request: Request,
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    limiter: LimiterDep,
    limits: LimitsDep,
) -> None:
    """Логін: пара (IP, email) суворіше, IP загалом м'якше. Усе ДО перевірки пароля (Argon2).

    Пара не дає чужому IP заблокувати Алісу: ключ містить і адресу того, хто стукає. Ліміт за
    IP ловить spraying: один пароль проти багатьох email, де кожна пара лишається під лімітом.
    Форма та сама, що в ендпоінті: FastAPI кешує залежність, тож розбирається один раз.

    Порядок важливий: СПЕРШУ IP, потім пара. Заблокований IP не доходить до лічильників пар,
    інакше кожен новий email створював би ще один ключ у сховищі (у пам'яті записи живуть до
    кінця вікна, а в Redis це реальні ключі й навантаження). Побічний ефект навмисний: спроба,
    відхилена лімітом пари, теж лічиться в IP («лічимо кожну спробу»).
    """
    ip = client_ip(request)
    await limiter.hit(limits.login_ip, "login", "ip", ip)
    # Нормалізований email, щоб A@x.com і a@x.com були одним ключем; сміття лишається як є
    email = normalize_email(form.username) or form.username.strip().lower()
    await limiter.hit(limits.login, "login", "pair", ip, _digest(email))


# auto_error=False: відсутній заголовок обробляємо самі, щоб усі 401 мали однакове тіло
# і заголовок WWW-Authenticate (дає один обробник InvalidCredentialsError)
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)


async def get_current_user(
    token: Annotated[str | None, Depends(oauth2_scheme)],
    repo: UserRepoDep,
    limiter: LimiterDep,
    limits: LimitsDep,
) -> User:
    """Користувач із токена. Підпис доводить лише, що токен видали ми; чи існує користувач
    і чи активний він зараз, знає тільки база (токен не відкликається до exp).

    Ліміт за id користувача стоїть тут, а не в кожному ендпоінті: будь-який захищений
    маршрут бере користувача саме звідси, тож забути ліміт не вийде. Він іде одразу після
    розбору токена і ДО запиту в базу: потік дійсних токенів не б'є по базі. Запити без
    токена чи з недійсним токеном ліміту не споживають (це 401 без дорогої роботи).
    """
    if token is None:
        raise InvalidCredentialsError
    user_id = decode_access_token(token)
    # fail-open: це ліміт доступності, не безпеки (дані й так відфільтровані за owner_id).
    # Недоступний Redis не повинен робити недоступним увесь застосунок
    await limiter.hit(limits.default, "user", str(user_id), fail_open=True)
    user = await repo.get_by_id(user_id)
    if user is None or not user.is_active:
        raise InvalidCredentialsError
    # Повертаємо публічну модель: hashed_password далі за ланцюжок залежностей не йде
    return User.model_validate(user, from_attributes=True)


CurrentUser = Annotated[User, Depends(get_current_user)]


async def require_admin(current_user: CurrentUser) -> User:
    """Лише для адмінів. Спершу get_current_user: без токена це 401, не 403.

    Роль береться з бази на кожен запит (не з токена), тож зміна ролі діє одразу.
    """
    if current_user.role is not Role.ADMIN:
        raise ForbiddenError
    return current_user


AdminUser = Annotated[User, Depends(require_admin)]
