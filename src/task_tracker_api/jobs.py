"""Постановка фонових задач у чергу (бік API). Виконує їх воркер: див. worker.py.

Черга не є джерелом правди: у docker-compose.yml Redis без тому й AOF, тож пересоздання
контейнера стирає непрочитані задачі. Для вітального листа це допустимо (див. примітку там
про критичні задачі).

Пул з'єднань з Redis живе в lifespan застосунку (api.py): відкривається на старті, лежить у
app.state, віддається ендпоінтам залежністю get_task_queue і закривається при зупинці.
"""

import asyncio
import contextlib
import dataclasses
import json
import logging
from typing import Any, cast

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings
from arq.jobs import Job
from fastapi import Request
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

SEND_WELCOME_EMAIL = "send_welcome_email"
# Скільки чекаємо на Redis при постановці й на старті. Це бекграунд після відповіді, але
# зависла операція тримала б з'єднання й пам'ять, а на старті гальмувала б запуск
CONNECT_TIMEOUT_SECONDS = 2.0


def _encode_unknown(value: object) -> str:
    """Те, чого JSON не вміє. Виняток (результат невдалої задачі) стає рядком «Тип: текст»;
    решта типів (datetime, set, довільні об'єкти) помилка: у чергу кладемо лише прості дані."""
    if isinstance(value, Exception):
        return f"{type(value).__name__}: {value}"
    raise TypeError(f"{type(value).__name__} не серіалізується в JSON")


def serialize_job(data: dict[str, Any]) -> bytes:
    """JSON замість типового pickle в arq. Навіщо:
    - безпека: pickle.loads виконує код, закладений у даних. Хто може записати в Redis
      (скомпрометований сервіс, відкритий порт, спільний Redis), той отримує виконання коду
      на воркері. json.loads лише розбирає дані, виконувати нічого не може;
    - сумісність: pickle прив'язаний до версії Python і шляхів до класів, JSON ні, і його
      читає будь-яка мова та людина в redis-cli;
    - строгість: у задачу не потрапить складний об'єкт, лише числа, рядки, списки, словники.
    Той самий серіалізатор мусить стояти і на боці API (пул), і на боці воркера."""
    return json.dumps(data, default=_encode_unknown, separators=(",", ":")).encode()


def deserialize_job(raw: bytes) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads(raw))


async def create_queue_pool(settings: RedisSettings) -> ArqRedis:
    """Пул із НАШИМ серіалізатором. Усі, хто створює пул до черги (API, тести), беруть його
    звідси: пул із типовим pickle не прочитає JSON-задач і результатів."""
    return await create_pool(
        settings, job_serializer=serialize_job, job_deserializer=deserialize_job
    )


def queue_job(pool: ArqRedis, job_id: str) -> Job:
    """Дескриптор задачі, що читає результат НАШИМ десеріалізатором. Job(id, redis=pool) сам
    бере pickle (десеріалізатор пулу він не успадковує), тож вручну його не збирати."""
    return Job(job_id, redis=pool, _deserializer=deserialize_job)


def welcome_email_job_id(user_id: int) -> str:
    """Один лист на користувача: те саме id вдруге в чергу не потрапить (arq поверне None)."""
    return f"welcome-email:{user_id}"


class TaskQueue:
    """Ставить задачі в arq. Збій черги НЕ кидає виняток: користувача вже збережено, і
    відмовляти в реєстрації через лист було б гірше, ніж лист пропустити (є лог).

    Адреса приходить готовою (RedisSettings з наших Settings), тут її не розбираємо.
    """

    def __init__(
        self, redis_settings: RedisSettings, *, timeout: float = CONNECT_TIMEOUT_SECONDS
    ) -> None:
        # Копія з іншим conn_retries: arq за замовчуванням пробує з'єднатися 5 разів по секунді,
        # а нам потрібна одна швидка спроба. Копія, щоб не міняти об'єкт, який дали ззовні
        # (ті самі налаштування використовує воркер, і йому повтори якраз потрібні)
        self._settings = dataclasses.replace(redis_settings, conn_retries=0)
        self._timeout = timeout
        self._pool: ArqRedis | None = None

    async def connect(self) -> None:
        """Відкриває пул на старті застосунку. Redis недоступний: застосунок усе одно
        стартує (реєстрація важливіша за лист), а пул відкриється при першій постановці."""
        try:
            async with asyncio.timeout(self._timeout):
                await self._ensure_pool()
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning(
                "Черга задач недоступна на старті (%s): листи не ставитимуться, доки Redis "
                "не повернеться",
                type(exc).__name__,
            )
            await self.close()

    async def _ensure_pool(self) -> ArqRedis:
        if self._pool is None:
            self._pool = await create_queue_pool(self._settings)
        return self._pool

    async def enqueue_welcome_email(self, user_id: int) -> None:
        try:
            async with asyncio.timeout(self._timeout):
                pool = await self._ensure_pool()
                job = await pool.enqueue_job(
                    SEND_WELCOME_EMAIL, user_id, _job_id=welcome_email_job_id(user_id)
                )
        except (RedisError, OSError, TimeoutError) as exc:
            logger.error(
                "Не вдалося поставити вітальний лист у чергу (user_id=%d): %s",
                user_id,
                type(exc).__name__,
            )
            await self.close()  # наступна спроба відкриє з'єднання заново
            return
        if job is None:
            logger.info("Вітальний лист для user_id=%d уже в черзі чи оброблений", user_id)
        else:
            logger.info("Вітальний лист для user_id=%d поставлено в чергу", user_id)

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            # З'єднання могло вже померти: закривати нічого, і це не помилка
            with contextlib.suppress(RedisError, OSError):
                await pool.aclose()


def get_task_queue(request: Request) -> TaskQueue:
    """Залежність: черга, створена в lifespan. Без lifespan (наприклад, TestClient не в
    `with`) її нема, і це помилка налаштування тесту, а не ситуація для тихого обхідного шляху."""
    queue: TaskQueue = request.app.state.task_queue
    return queue
