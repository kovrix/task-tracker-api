import os

# Має виконатися ДО імпорту task_tracker_api: api.py створює Settings під час імпорту, а в CI
# немає .env. Присвоєння (не setdefault), щоб тести не залежали від секрету розробника.
# DATABASE_URL тут не чіпаємо: тестам потрібна справжня база, а не підміна.
os.environ["JWT_SECRET"] = "test-only-secret-not-for-production-use-0123456789"
# Усі тести йдуть з одного IP (127.0.0.1): звичайні ліміти ламали б будь-який тест, що
# реєструє кількох користувачів. Ліміти перевіряють окремі тести через rate_limit_config.
for _name in ("LOGIN", "LOGIN_IP", "REGISTER", "DEFAULT"):
    os.environ[f"RATE_LIMIT_{_name}"] = "1000000/minute"

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import limits.aio.storage.memory as limits_memory
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from fake_clock import FakeClock
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from limits import parse
from migration_db import MigrationDb
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from task_tracker_api import db, ratelimit
from task_tracker_api.api import app, get_repository
from task_tracker_api.deps import get_current_user
from task_tracker_api.models import Role, User
from task_tracker_api.ratelimit import RateLimiter, RateLimits, get_rate_limiter, get_rate_limits
from task_tracker_api.repository import InMemoryTaskRepository
from task_tracker_api.settings import get_settings

ROOT = Path(__file__).resolve().parent.parent
TEST_DB_NAME = "tracker_test"
DATABASE_URL = make_url(get_settings().database_url.get_secret_value())
TEST_DATABASE_URL = DATABASE_URL.set(database=TEST_DB_NAME)
# CREATE/DROP DATABASE не можна виконати з бази, яку видаляємо, тож заходимо в службову
ADMIN_DATABASE_URL = DATABASE_URL.set(database="postgres")


@pytest.fixture
def repo() -> InMemoryTaskRepository:
    """Свіже порожнє сховище для кожного тесту."""
    return InMemoryTaskRepository()


# Залогінений користувач для тестів із in-memory сховищем: токени й база тут ні до чого
TEST_USER = User(
    id=1,
    email="owner@example.com",  # pyright: ignore[reportArgumentType]
    is_active=True,
    role=Role.USER,
    created_at=datetime(2026, 1, 1, tzinfo=UTC),
)


@pytest.fixture
def client(repo: InMemoryTaskRepository) -> Iterator[TestClient]:
    """TestClient з in-memory сховищем і підміненим get_current_user (власник TEST_USER)."""
    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_current_user] = lambda: TEST_USER
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _run_migrations(url: str) -> None:
    """alembic upgrade head на тестову базу: схема така сама, як на проді, а не create_all."""
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["sqlalchemy_url"] = url
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")


@pytest_asyncio.fixture(scope="session")
async def test_engine() -> AsyncIterator[AsyncEngine]:
    """Окрема база tracker_test: створюється з міграцій і видаляється наприкінці сесії."""
    # Запобіжник: ніколи не видаляти основну базу, навіть якщо хтось змінить константи
    assert DATABASE_URL.database != TEST_DB_NAME

    admin = create_async_engine(
        ADMIN_DATABASE_URL, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    async with admin.connect() as conn:
        # Якщо минулий запуск впав і лишив базу, починаємо з чистої
        await conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)"))
        await conn.execute(text(f"CREATE DATABASE {TEST_DB_NAME}"))

    try:
        url = TEST_DATABASE_URL.render_as_string(hide_password=False)
        # Alembic сам викликає asyncio.run, а ми вже в робочому циклі подій: окремий потік
        await asyncio.to_thread(_run_migrations, url)
        engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
        try:
            yield engine
        finally:
            await engine.dispose()
    finally:
        async with admin.connect() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)"))
        await admin.dispose()


@pytest_asyncio.fixture
async def connection(test_engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """З'єднання із зовнішньою транзакцією, яка завжди відкочується в кінці тесту.

    Спільна основа для db_session і pg_client: усе, що зроблено через це з'єднання
    (навіть з commit() у коді під тестом), зникає, тож тести не бачать слідів одне одного.
    """
    async with test_engine.connect() as conn:
        outer = await conn.begin()
        try:
            yield conn
        finally:
            await outer.rollback()


@pytest_asyncio.fixture
async def db_session(connection: AsyncConnection) -> AsyncIterator[AsyncSession]:
    """Сесія на спільному з'єднанні.

    create_savepoint: session.commit() у коді під тестом лише звільняє SAVEPOINT,
    а справжній COMMIT не відбувається, тож зовнішній rollback скасовує все.
    """
    session = AsyncSession(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    try:
        yield session
    finally:
        await session.close()


@pytest.fixture
def patched_session_local(
    connection: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> async_sessionmaker[AsyncSession]:
    """Підміняє db.SessionLocal фабрикою на тестовому з'єднанні (SAVEPOINT замість COMMIT).

    Справжній get_session лишається в роботі й створює нову сесію на кожен запит.
    """
    factory = async_sessionmaker(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    monkeypatch.setattr(db, "SessionLocal", factory)
    return factory


@pytest_asyncio.fixture
async def pg_client(
    patched_session_local: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncClient]:
    """HTTP-клієнт до справжнього застосунку: HTTP → get_repository → get_session → Postgres.

    httpx + ASGITransport працюють у тому ж циклі подій, що й тест (з'єднання asyncpg
    прив'язане до свого циклу, тож синхронний TestClient тут не годиться).
    """
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


AuthHeaders = Callable[[str], Awaitable[dict[str, str]]]


@pytest.fixture
def auth_headers(pg_client: AsyncClient) -> AuthHeaders:
    """Фабрика: реєструє користувача із цим email і повертає заголовок Authorization.

    Справжній шлях (POST /users, POST /auth/token), без підміни get_current_user.
    """

    async def make(email: str) -> dict[str, str]:
        password = "correct horse battery"
        registered = await pg_client.post("/users", json={"email": email, "password": password})
        assert registered.status_code == 201
        login = await pg_client.post("/auth/token", data={"username": email, "password": password})
        assert login.status_code == 200
        return {"Authorization": f"Bearer {login.json()['access_token']}"}

    return make


MIGRATION_DB_NAME = "tracker_migration_test"


@pytest_asyncio.fixture
async def migration_db() -> AsyncIterator[MigrationDb]:
    """Порожня окрема база для тестів міграцій; видаляється після тесту.

    Далі тест сам викликає await migration_db.start(<ревізія перед міграцією>).
    """
    assert DATABASE_URL.database != MIGRATION_DB_NAME  # запобіжник: не чіпати основну базу
    admin = create_async_engine(
        ADMIN_DATABASE_URL, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    async with admin.connect() as conn:
        await conn.execute(text(f"DROP DATABASE IF EXISTS {MIGRATION_DB_NAME} WITH (FORCE)"))
        await conn.execute(text(f"CREATE DATABASE {MIGRATION_DB_NAME}"))
    db_under_test = MigrationDb(DATABASE_URL.set(database=MIGRATION_DB_NAME))
    try:
        yield db_under_test
    finally:
        await db_under_test.dispose()
        async with admin.connect() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS {MIGRATION_DB_NAME} WITH (FORCE)"))
        await admin.dispose()


RateLimitConfig = Callable[..., None]


@pytest.fixture
def rate_limit_config() -> Iterator[RateLimitConfig]:
    """Підміняє ліміти й сховище лічильників (свіже на кожен тест).

    Без виклику діють щедрі ліміти з env (див. початок файлу). Викликати ПІСЛЯ підготовки
    користувачів і токенів, щоб підготовка не споживала тісні ліміти.
    """

    def apply(
        *,
        login: str = "3/minute",
        login_ip: str = "5/minute",
        register: str = "2/minute",
        default: str = "4/minute",
    ) -> None:
        limits = RateLimits(
            login=parse(login),
            login_ip=parse(login_ip),
            register=parse(register),
            default=parse(default),
        )
        limiter = RateLimiter("async+memory://")
        app.dependency_overrides[get_rate_limits] = lambda: limits
        app.dependency_overrides[get_rate_limiter] = lambda: limiter

    yield apply
    app.dependency_overrides.pop(get_rate_limits, None)
    app.dependency_overrides.pop(get_rate_limiter, None)


ClientFrom = Callable[[str], AsyncClient]


@pytest.fixture
def client_from(patched_session_local: async_sessionmaker[AsyncSession]) -> ClientFrom:
    """Фабрика клієнтів із заданою адресою (request.client.host) до справжнього застосунку."""

    def make(ip: str) -> AsyncClient:
        transport = ASGITransport(app=app, client=(ip, 12345))
        return AsyncClient(transport=transport, base_url="http://test")

    return make


@pytest.fixture(autouse=True)
def reset_rate_limiter_singletons() -> Iterator[None]:
    """Лічильники живуть у пам'яті процесу, тож без скидання один тест псував би інший.

    Скидаємо кеш синглтонів до й після кожного тесту: наступний get_rate_limiter() створює
    нове порожнє сховище. Підмінений через rate_limit_config обмежувач і так свіжий на тест.
    """
    get_rate_limiter.cache_clear()
    get_rate_limits.cache_clear()
    yield
    get_rate_limiter.cache_clear()
    get_rate_limits.cache_clear()


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Підміняє час там, де його читає обмежувач: у сховищі limits і в нашому ratelimit.

    Підміняється лише змінна `time` у цих двох модулях, а не глобальний time.time():
    asyncio, логування й решта бібліотек живуть зі справжнім часом. Запитувати цю фікстуру
    слід ДО створення обмежувача (фікстури rate_limit_config / limiter).
    """
    clock = FakeClock()
    monkeypatch.setattr(limits_memory, "time", clock)
    monkeypatch.setattr(ratelimit, "time", clock)
    return clock
