"""Ручна перевірка роботи з Postgres: додати, прочитати невиконані, позначити виконаною.

Запуск (потрібен `docker compose up -d db`):
    uv run python scratch/db_try.py
"""

import asyncio

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from task_tracker_api.db import SessionLocal, TaskRow, engine


async def main() -> None:
    async with SessionLocal() as session:
        # 1. Додаємо задачу
        task = TaskRow(title="Спробувати SQLAlchemy")
        session.add(task)
        await session.commit()
        print(f"Додано: id={task.id} title={task.title!r} done={task.done}")

        # 2. Читаємо всі невиконані
        result = await session.scalars(
            select(TaskRow).where(TaskRow.done.is_(False)).order_by(TaskRow.id)
        )
        pending = list(result)
        print(f"\nНевиконані ({len(pending)}):")
        for t in pending:
            print(f"  [{t.id}] {t.title!r}")

        # 3. Позначаємо одну виконаною (ту, яку щойно додали)
        task.done = True
        await session.commit()
        print(f"\nПозначено виконаною: id={task.id}")

        # 4. Показуємо результат
        result = await session.scalars(select(TaskRow).order_by(TaskRow.id))
        print("\nУсі задачі:")
        for t in result:
            mark = "x" if t.done else " "
            print(f"  [{mark}] {t.id}: {t.title!r}")

    # 5. CHECK-обмеження має відхилити порожню назву
    async with SessionLocal() as session:
        session.add(TaskRow(title=""))
        try:
            await session.commit()
        except IntegrityError as e:
            await session.rollback()
            print(f"\nПорожню назву відхилено базою: {e.orig}")
        else:
            print("\n!!! Порожню назву збережено: CHECK-обмеження не працює")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
