import asyncio
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint

from task_tracker_api.deps import (
    RATE_LIMITED_RESPONSE,
    UNAUTHORIZED_RESPONSE,
    CurrentUser,
    LimiterDep,
    PostgresProbeDep,
    SessionDep,
)
from task_tracker_api.errors import (
    EmailAlreadyExistsError,
    ForbiddenError,
    InvalidCredentialsError,
    NotFoundError,
    RateLimitedError,
    RateLimiterUnavailableError,
)
from task_tracker_api.health import HealthResponse, overall
from task_tracker_api.jobs import TaskQueue
from task_tracker_api.models import Task, TaskCreate, TaskUpdate
from task_tracker_api.repository import PostgresTaskRepository, TaskRepository
from task_tracker_api.routers import admin, auth, users
from task_tracker_api.settings import get_settings

# basicConfig нічого не робить, якщо root-логер вже налаштований (наприклад, pytest)
settings = get_settings()
logging.basicConfig(level=settings.log_level, format="%(levelname)-9s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Пул черги відкривається на старті й закривається при зупинці (ендпоінти беруть його
    залежністю get_task_queue). Недоступний Redis старт не зупиняє: див. TaskQueue.connect."""
    queue = TaskQueue(get_settings().queue_redis_settings())
    await queue.connect()
    app.state.task_queue = queue
    try:
        yield
    finally:
        await queue.close()


app = FastAPI(title="Task Tracker API", lifespan=lifespan)
app.include_router(admin.router)
app.include_router(auth.router)
app.include_router(users.router)

# Middleware, доданий пізніше, обгортає попередні. CORS іде першим, тож log_requests
# стоїть зовні й логує також preflight-запити OPTIONS, на які CORS відповідає сам.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
    # Retry-After потрібен фронтенду (інакше браузер сховає заголовок від скрипта)
    expose_headers=["X-Process-Time", "Retry-After"],
)


@app.middleware("http")
async def log_requests(request: Request, call_next: RequestResponseEndpoint) -> Response:
    start = time.perf_counter()
    status_code = 500  # якщо call_next кине виняток, відповідь стане 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        elapsed_ms = (time.perf_counter() - start) * 1000
        response.headers["X-Process-Time"] = f"{elapsed_ms:.1f}ms"
        return response
    finally:
        elapsed_ms = (time.perf_counter() - start) * 1000
        logger.info(
            "%s %s → %d (%.1fms)", request.method, request.url.path, status_code, elapsed_ms
        )


async def get_repository(session: SessionDep) -> TaskRepository:
    """Нове сховище на запит: сесія й транзакція живуть рівно один запит."""
    return PostgresTaskRepository(session)


RepoDep = Annotated[TaskRepository, Depends(get_repository)]

# Усі маршрути /tasks* захищені: 401 без токена, 429 при перевищенні ліміту на користувача
TASK_RESPONSES = UNAUTHORIZED_RESPONSE | RATE_LIMITED_RESPONSE


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 без поля input: типова відповідь повертає введені значення, зокрема паролі.

    Фільтрувати лише loc=password мало: при відсутньому полі (наприклад, email) input
    містить усе тіло запиту, разом із паролем. Такі відповіді можуть потрапити в логи
    проксі, Sentry чи трасування.
    """
    errors = [{k: v for k, v in error.items() if k != "input"} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


@app.exception_handler(NotFoundError)
async def not_found_handler(request: Request, exc: NotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(InvalidCredentialsError)
async def invalid_credentials_handler(
    request: Request, exc: InvalidCredentialsError
) -> JSONResponse:
    # Усі 401 мають WWW-Authenticate: Bearer (RFC 6750); причину не розкриваємо
    return JSONResponse(
        status_code=401, content={"detail": str(exc)}, headers={"WWW-Authenticate": "Bearer"}
    )


@app.exception_handler(ForbiddenError)
async def forbidden_handler(request: Request, exc: ForbiddenError) -> JSONResponse:
    return JSONResponse(status_code=403, content={"detail": str(exc)})


@app.exception_handler(RateLimitedError)
async def rate_limited_handler(request: Request, exc: RateLimitedError) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"detail": str(exc)},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.exception_handler(RateLimiterUnavailableError)
async def rate_limiter_unavailable_handler(
    request: Request, exc: RateLimiterUnavailableError
) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(EmailAlreadyExistsError)
async def email_exists_handler(request: Request, exc: EmailAlreadyExistsError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse, "description": "Postgres недоступний."}},
)
async def health(postgres_probe: PostgresProbeDep, limiter: LimiterDep) -> JSONResponse:
    """200 ok/degraded; 503 лише коли лежить Postgres.

    Redis не робить екземпляр «хворим»: для більшості ендпоінтів ліміт fail-open, а 503 тут
    вивів би з ротації всі репліки через допоміжний сервіс. Про збій Redis кажуть
    status=degraded і лог. Без токена й без ліміту: це проба для балансувальника.
    """
    postgres, redis = await asyncio.gather(postgres_probe(), limiter.healthy())
    result = overall(postgres, redis)
    return JSONResponse(
        status_code=200 if postgres else 503, content=result.model_dump(mode="json")
    )


@app.get("/tasks", responses=TASK_RESPONSES)
async def list_tasks(
    repo: RepoDep,
    current_user: CurrentUser,
    done: Annotated[bool | None, Query(description="Фільтр за статусом виконання")] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="Максимум задач у відповіді")] = 10,
    offset: Annotated[int, Query(ge=0, description="Пропустити перші N задач")] = 0,
) -> list[Task]:
    return await repo.list_tasks(owner_id=current_user.id, done=done, limit=limit, offset=offset)


@app.get("/tasks/{task_id}", responses=TASK_RESPONSES)
async def get_task(task_id: int, repo: RepoDep, current_user: CurrentUser) -> Task:
    return await repo.get(task_id, owner_id=current_user.id)


@app.post("/tasks", status_code=201, responses=TASK_RESPONSES)
async def create_task(task_create: TaskCreate, repo: RepoDep, current_user: CurrentUser) -> Task:
    return await repo.add(task_create.title, owner_id=current_user.id)


@app.patch("/tasks/{task_id}", responses=TASK_RESPONSES)
async def update_task(
    task_id: int, patch: TaskUpdate, repo: RepoDep, current_user: CurrentUser
) -> Task:
    return await repo.update(
        task_id, patch.model_dump(exclude_unset=True), owner_id=current_user.id
    )


@app.delete("/tasks/{task_id}", status_code=204, responses=TASK_RESPONSES)
async def delete_task(task_id: int, repo: RepoDep, current_user: CurrentUser) -> None:
    await repo.delete(task_id, owner_id=current_user.id)
