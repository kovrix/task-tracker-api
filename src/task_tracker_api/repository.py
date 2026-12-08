from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from task_tracker_api.db import TaskRow
from task_tracker_api.errors import NotFoundError
from task_tracker_api.models import Task


class TaskRepository(Protocol):
    """Усі методи працюють лише із задачами власника owner_id.

    owner_id обов'язковий і лише іменований, без значення за замовчуванням: забути його
    неможливо (pyright, TypeError), а два int поспіль (task_id, owner_id) не переплутати.
    Чужа задача для методу «не існує»: NotFoundError, той самий, що й для відсутньої, щоб
    не розкривати існування чужих id.
    """

    async def list_tasks(
        self, *, owner_id: int, done: bool | None = None, limit: int = 10, offset: int = 0
    ) -> list[Task]: ...

    async def get(self, task_id: int, *, owner_id: int) -> Task:
        """Raises NotFoundError, якщо задачі немає або вона чужа."""
        ...

    async def add(self, title: str, *, owner_id: int) -> Task: ...

    async def update(self, task_id: int, changes: Mapping[str, Any], *, owner_id: int) -> Task:
        """Raises NotFoundError, якщо задачі немає або вона чужа."""
        ...

    async def delete(self, task_id: int, *, owner_id: int) -> None:
        """Raises NotFoundError, якщо задачі немає або вона чужа."""
        ...


class InMemoryTaskRepository:
    def __init__(self, tasks: Iterable[tuple[int, Task]] = ()) -> None:
        """tasks: пари (owner_id, задача) для початкових даних."""
        seed = list(tasks)
        self._tasks: dict[int, Task] = {task.id: task for _, task in seed}
        self._owners: dict[int, int] = {task.id: owner_id for owner_id, task in seed}
        self._next_id: int = max(self._tasks, default=0) + 1

    def _owned(self, task_id: int, owner_id: int) -> Task:
        task = self._tasks.get(task_id)
        # Чужа задача не відрізняється від відсутньої
        if task is None or self._owners[task_id] != owner_id:
            raise NotFoundError("Task", task_id)
        return task

    async def list_tasks(
        self, *, owner_id: int, done: bool | None = None, limit: int = 10, offset: int = 0
    ) -> list[Task]:
        tasks = [
            t
            for t in self._tasks.values()
            if self._owners[t.id] == owner_id and (done is None or t.done == done)
        ]
        return tasks[offset : offset + limit]

    async def get(self, task_id: int, *, owner_id: int) -> Task:
        return self._owned(task_id, owner_id)

    async def add(self, title: str, *, owner_id: int) -> Task:
        task = Task(id=self._next_id, title=title)
        self._tasks[task.id] = task
        self._owners[task.id] = owner_id
        self._next_id += 1
        return task

    async def update(self, task_id: int, changes: Mapping[str, Any], *, owner_id: int) -> Task:
        task = self._owned(task_id, owner_id)
        # model_validate замість model_copy: повторна перевірка злитих даних
        updated = Task.model_validate(task.model_dump() | dict(changes))
        self._tasks[task_id] = updated
        return updated

    async def delete(self, task_id: int, *, owner_id: int) -> None:
        self._owned(task_id, owner_id)
        del self._tasks[task_id]
        del self._owners[task_id]


class PostgresTaskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _owned_row(self, task_id: int, owner_id: int) -> TaskRow:
        # Власник у самому запиті (WHERE id = :id AND owner_id = :owner), а не порівняння після
        # завантаження: чужий рядок не потрапляє в пам'ять, і між «знайшли» та «перевірили»
        # немає проміжку. session.get() тут не годиться: він шукає лише за первинним ключем.
        result = await self._session.execute(
            select(TaskRow).where(TaskRow.id == task_id, TaskRow.owner_id == owner_id)
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise NotFoundError("Task", task_id)
        return row

    async def list_tasks(
        self, *, owner_id: int, done: bool | None = None, limit: int = 10, offset: int = 0
    ) -> list[Task]:
        # ORDER BY обов'язковий: без нього OFFSET/LIMIT дають непередбачуваний порядок
        query = select(TaskRow).where(TaskRow.owner_id == owner_id).order_by(TaskRow.id)
        if done is not None:
            query = query.where(TaskRow.done == done)
        query = query.offset(offset).limit(limit)
        result = await self._session.execute(query)
        rows = result.scalars().all()
        return [Task.model_validate(row, from_attributes=True) for row in rows]

    async def get(self, task_id: int, *, owner_id: int) -> Task:
        row = await self._owned_row(task_id, owner_id)
        return Task.model_validate(row, from_attributes=True)

    async def add(self, title: str, *, owner_id: int) -> Task:
        row = TaskRow(title=title, owner_id=owner_id)
        self._session.add(row)
        await self._session.flush()  # коміт робить get_session наприкінці запиту
        await self._session.refresh(row)
        return Task.model_validate(row, from_attributes=True)

    async def update(self, task_id: int, changes: Mapping[str, Any], *, owner_id: int) -> Task:
        row = await self._owned_row(task_id, owner_id)
        for key, value in changes.items():
            setattr(row, key, value)
        await self._session.flush()  # коміт робить get_session наприкінці запиту
        await self._session.refresh(row)
        return Task.model_validate(row, from_attributes=True)

    async def delete(self, task_id: int, *, owner_id: int) -> None:
        row = await self._owned_row(task_id, owner_id)
        await self._session.delete(row)
        await self._session.flush()
