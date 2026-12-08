"""Проблема N+1 на справжніх моделях Project/TaskRow, усередині транзакції з rollback.

Запуск (потрібен `docker compose up -d db` і `alembic upgrade head`):
    uv run python scratch/n_plus_one.py

Нічого не фіксуємо: дані вставляються через flush() і зникають через rollback().
Усередині транзакції запити бачать власні незафіксовані рядки, тож N+1 відтворюється
так само, як із commit(), але база лишається чистою: усе або нічого.
"""

import asyncio

from sqlalchemy import event, func, select
from sqlalchemy.exc import InvalidRequestError, MissingGreenlet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, lazyload, selectinload

from task_tracker_api.db import Project, TaskRow
from task_tracker_api.settings import get_settings

# Окремий рушій: echo=True друкує кожен SQL, а в основному застосунку шуму не буде
engine = create_async_engine(get_settings().database_url.get_secret_value(), echo=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

# Префікс імені, щоб запити стосувалися лише наших проєктів, навіть якщо в базі є справжні
PREFIX = "n1-demo "
OURS = Project.name.like(f"{PREFIX}%")

# --- Лічильник запитів -------------------------------------------------------
# echo=True лише друкує SQL, а рахувати треба самим: подія спрацьовує на кожен запит
queries = 0


@event.listens_for(engine.sync_engine, "before_cursor_execute")
def count(*_args: object) -> None:
    global queries
    queries += 1


def section(title: str) -> None:
    """Розділювач у потоці SQL і скидання лічильника перед сценарієм."""
    global queries
    queries = 0
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


def report(label: str) -> None:
    print(f"\n>>> {label}: запитів = {queries}")


async def count_ours() -> int:
    """Скільки наших проєктів бачить ІНШЕ з'єднання (тобто що вже зафіксовано)."""
    async with SessionLocal() as other:
        return (await other.scalar(select(func.count()).select_from(Project).where(OURS))) or 0


# --- Сценарії ----------------------------------------------------------------
async def seed(session: AsyncSession) -> None:
    """3 проєкти по 3 задачі: flush() замість commit(), транзакція лишається відкритою."""
    section("0. Наповнення: 3 проєкти x 3 задачі, flush() без commit()")
    session.add_all(
        Project(
            name=f"{PREFIX}{p}",
            # SQLAlchemy сама вставить задачі й проставить project_id завдяки relationship
            tasks=[TaskRow(title=f"Задача {p}.{t}") for t in range(1, 4)],
        )
        for p in range(1, 4)
    )
    await (
        session.flush()
    )  # INSERT-и йдуть у відкриту транзакцію; без flush читання їх не побачило б
    # Забуваємо створені об'єкти: інакше tasks уже лежали б у пам'яті, і ліниве
    # завантаження не відтворилося б. Наступні select-и читають дані з бази, але
    # в межах тієї ж транзакції, тож бачать наші незафіксовані рядки.
    session.expunge_all()
    report("наповнення")
    print(f"Інше з'єднання бачить наших проєктів: {await count_ours()} (транзакція не зафіксована)")


async def lazy_access_fails(session: AsyncSession) -> None:
    section("1. project.tasks без завантаження")
    project = (await session.scalars(select(Project).where(OURS).limit(1))).one()
    try:
        print(project.tasks)
    except InvalidRequestError as e:
        # lazy="raise" на Project.tasks: незавантажене звернення дозволено лише як помилку
        print(f"\n!!! {type(e).__name__}: {e}")
    report("lazy='raise' (за замовчуванням у нашій моделі)")

    section("1b. Те саме з lazy='select' (звичайна поведінка) у async")
    session.expunge_all()
    project = (
        await session.scalars(select(Project).where(OURS).options(lazyload(Project.tasks)).limit(1))
    ).one()
    try:
        print(project.tasks)
    except MissingGreenlet as e:
        # Ліниве завантаження потребує синхронного вводу-виводу всередині async-коду
        print(f"\n!!! {type(e).__name__}: {e}")
    report("lazyload без await")
    session.expunge_all()


async def lazy_load_tasks(session: AsyncSession, project: Project) -> list[TaskRow]:
    """Ліниве завантаження в async: run_sync заходить у синхронний код, де воно дозволене.

    Кожен виклик = окремий SELECT ... WHERE project_id = ?
    """

    def load(_session: Session) -> list[TaskRow]:
        return list(project.tasks)

    return await session.run_sync(load)


async def naive_loop(session: AsyncSession) -> None:
    """Класичний N+1: 1 запит на проєкти + по одному на кожен проєкт."""
    section("2. Наївний цикл: ліниве завантаження tasks для кожного проєкту")
    # lazyload перебиває lazy="raise" лише для цього запиту
    projects = (
        await session.scalars(
            select(Project).where(OURS).options(lazyload(Project.tasks)).order_by(Project.id)
        )
    ).all()
    for project in projects:
        tasks = await lazy_load_tasks(session, project)
        print(f"{project.name}: {len(tasks)} задач")
    report(f"цикл по {len(projects)} проєктах (очікуємо 1 + N = {1 + len(projects)})")
    session.expunge_all()


async def with_selectinload(session: AsyncSession) -> None:
    """selectinload: усі задачі одним додатковим запитом з IN (...)."""
    section("3. selectinload: задачі одним запитом")
    projects = (
        await session.scalars(
            select(Project).where(OURS).options(selectinload(Project.tasks)).order_by(Project.id)
        )
    ).all()
    for project in projects:
        # Усе вже завантажено: жодних нових запитів
        print(f"{project.name}: {len(project.tasks)} задач")
    report("selectinload (очікуємо 2, незалежно від кількості проєктів)")


async def main() -> None:
    try:
        async with SessionLocal() as session:
            await seed(session)
            await lazy_access_fails(session)
            await naive_loop(session)
            await with_selectinload(session)

            section("4. rollback(): усе або нічого")
            await session.rollback()
            print(f"Після rollback наших проєктів у базі: {await count_ours()}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
