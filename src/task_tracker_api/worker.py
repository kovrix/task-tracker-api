"""Воркер фонових задач (arq). Запуск: uv run arq task_tracker_api.worker.WorkerSettings

Семантика arq: «принаймні один раз». Якщо воркер упав посеред задачі, її виконають знову, тож
кожна задача має бути ідемпотентною: повторний запуск не повинен давати повторного ефекту.
"""

import logging
from collections.abc import Sequence
from typing import Any

from arq import Retry
from arq.cron import CronJob
from arq.jobs import Deserializer, Serializer
from arq.typing import StartupShutdown, WorkerCoroutine
from arq.worker import Function

from task_tracker_api import db
from task_tracker_api.jobs import deserialize_job, serialize_job, welcome_email_job_id
from task_tracker_api.mail import FakeMailClient, TemporaryMailError
from task_tracker_api.settings import get_settings
from task_tracker_api.user_repository import PostgresUserRepository

logger = logging.getLogger(__name__)

MAX_TRIES = 5
# Затримка перед повтором росте вдвічі: 2, 4, 8, 16 с (стеля 60). Змінна рівня модуля,
# щоб тести не чекали справжніх секунд.
RETRY_BASE_SECONDS = 2.0
RETRY_MAX_SECONDS = 60.0

WELCOME_SUBJECT = "Ласкаво просимо до Task Tracker"
WELCOME_BODY = "Вітаємо! Ваш акаунт створено, можна додавати задачі."


def retry_delay(job_try: int) -> float:
    return min(RETRY_BASE_SECONDS * 2 ** (job_try - 1), RETRY_MAX_SECONDS)


async def send_welcome_email(ctx: dict[str, Any], user_id: int) -> str:
    """Надсилає вітальний лист; повертає, що сталося (arq зберігає це як результат задачі).

    Ідемпотентність у три шари, бо жоден один не закриває всі збої:
    1. черга: job id welcome-email:<id> не дає поставити другу таку саму задачу;
    2. база: мітка users.welcome_email_sent_at; побачивши її, задача нічого не шле;
    3. пошта: idempotency_key; якщо воркер упав МІЖ відправленням і міткою, повтор шле з тим
       самим ключем, і провайдер дублікат ігнорує (меншого вікна без ключа не закрити).

    З'єднання з базою під час відправлення не тримаємо: читаємо, закриваємо сесію, шлемо,
    потім коротка сесія для мітки.

    Рішення: мітку ставимо ПІСЛЯ відправлення, а не до. Прапор «до» дає «не більше одного
    разу»: якщо воркер упав між прапором і відправленням, лист втрачено назавжди, а база
    стверджує, що він надісланий (брехня, яку не виправити); при тимчасовій помилці прапор ще
    й довелося б знімати. Прапор «після» дає «принаймні один раз»: єдиний збій (упали після
    відправлення, до мітки) завершується повтором, який ПОВТОРНО шле лише дублікат, а його
    гасить idempotency key. Так мітка завжди правдива: «надіслано» означає, що надіслано.
    """
    session_factory = ctx["session_factory"]
    mail: FakeMailClient = ctx["mail"]

    async with session_factory() as session:
        user = await PostgresUserRepository(session).get_by_id(user_id)
    if user is None:
        # Задачу ставлять після коміту, тож це не «ще не зафіксовано», а користувача видалено
        logger.warning("Вітальний лист: користувача %d не існує, пропускаю", user_id)
        return "user_missing"
    if not user.is_active:
        logger.info("Вітальний лист: користувач %d неактивний, пропускаю", user_id)
        return "user_inactive"
    if user.welcome_email_sent_at is not None:
        logger.info("Вітальний лист для %d уже надіслано, пропускаю", user_id)
        return "already_sent"

    try:
        await mail.send(
            to=user.email,
            subject=WELCOME_SUBJECT,
            body=WELCOME_BODY,
            idempotency_key=welcome_email_job_id(user_id),
        )
    except TemporaryMailError as exc:
        job_try: int = ctx["job_try"]
        if job_try >= MAX_TRIES:
            # Остання спроба: Retry тут лише відклав би провал на «вичерпано спроби» без
            # нашого логу. Кидаємо справжню помилку, задача завершується невдачею
            logger.error("Вітальний лист для %d: вичерпано %d спроб, здаюся", user_id, MAX_TRIES)
            raise
        delay = retry_delay(job_try)
        logger.warning(
            "Вітальний лист для %d: тимчасова помилка (спроба %d/%d), повтор через %.0f с",
            user_id,
            job_try,
            MAX_TRIES,
            delay,
        )
        raise Retry(defer=delay) from exc

    async with session_factory() as session:
        await PostgresUserRepository(session).mark_welcome_email_sent(user_id)
        await session.commit()
    return "sent"


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    # Та сама схема логів, що в api.py: arq налаштовує лише власні логери
    logging.basicConfig(level=settings.log_level, format="%(levelname)-9s %(name)s: %(message)s")
    # arq має власний обробник; без цього його рядки йшли б ще й у кореневий (дублі в консолі)
    logging.getLogger("arq").propagate = False
    # setdefault: тести підкладають свої залежності в ctx до старту
    ctx.setdefault("mail", FakeMailClient(settings.mail_fake_failures))
    if "session_factory" not in ctx:
        ctx["session_factory"] = db.SessionLocal
        ctx["owns_engine"] = True


async def shutdown(ctx: dict[str, Any]) -> None:
    if ctx.get("owns_engine"):
        await db.engine.dispose()


class WorkerSettings:
    # Анотації відповідають протоколу arq (WorkerSettingsBase): інакше pyright не пускає клас у
    # create_worker (список функцій інваріантний, а cron_jobs обов'язковий у протоколі)
    functions: Sequence[WorkerCoroutine | Function] = (send_welcome_email,)
    cron_jobs: Sequence[CronJob] | None = None
    on_startup: StartupShutdown | None = startup
    on_shutdown: StartupShutdown | None = shutdown
    redis_settings = get_settings().queue_redis_settings()
    max_tries = MAX_TRIES
    # Ті самі, що в пулі API (jobs.create_queue_pool): розбіжність зламала б читання черги
    job_serializer: Serializer | None = serialize_job
    job_deserializer: Deserializer | None = deserialize_job
