"""Контракт TaskRepository: ті самі тести для InMemory і Postgres реалізацій.

Фікстура any_repo параметризована, тож кожен тест виконується двічі. Тести не припускають
конкретних id: Postgres видає їх із послідовності, яку rollback не скидає.

Власники (owners) теж залежать від реалізації: у пам'яті це довільні числа, а в Postgres
справжні рядки users, бо tasks.owner_id є зовнішнім ключем.
"""

from typing import Any, NamedTuple

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from task_tracker_api.db import TaskRow, UserRow
from task_tracker_api.errors import NotFoundError
from task_tracker_api.models import Task
from task_tracker_api.repository import (
    InMemoryTaskRepository,
    PostgresTaskRepository,
    TaskRepository,
)

# Id, якого не буде ні в пам'яті, ні в послідовності тестової бази
MISSING_ID = 999_999


class Owners(NamedTuple):
    a: int
    b: int


@pytest.fixture
def postgres_repo(db_session: AsyncSession) -> PostgresTaskRepository:
    return PostgresTaskRepository(db_session)


@pytest_asyncio.fixture
async def postgres_owners(db_session: AsyncSession) -> Owners:
    """Два справжні користувачі: tasks.owner_id є FK на users.id."""
    ids: list[int] = []
    for email in ("owner-a@example.com", "owner-b@example.com"):
        user = UserRow(email=email, hashed_password="x")
        db_session.add(user)
        await db_session.flush()
        ids.append(user.id)
    return Owners(ids[0], ids[1])


@pytest.fixture(params=["memory", "postgres"])
def backend(request: pytest.FixtureRequest) -> str:
    """Спільний параметр: any_repo й owners завжди беруть одну реалізацію в межах тесту."""
    return request.param


@pytest.fixture
def any_repo(backend: str, request: pytest.FixtureRequest) -> TaskRepository:
    """Параметризована: кожен тест, що її бере, виконується для memory і postgres.

    Не плутати з repo з conftest.py: та завжди in-memory і потрібна для TestClient.

    getfixturevalue викликається ліниво: для "memory" база взагалі не піднімається.
    """
    if backend == "memory":
        return InMemoryTaskRepository()
    return request.getfixturevalue("postgres_repo")


@pytest.fixture
def owners(backend: str, request: pytest.FixtureRequest) -> Owners:
    if backend == "memory":
        return Owners(1, 2)
    return request.getfixturevalue("postgres_owners")


@pytest.fixture
def owner(owners: Owners) -> int:
    """Власник за замовчуванням для тестів, яким другий користувач не потрібен."""
    return owners.a


async def test_add_assigns_increasing_ids(any_repo: TaskRepository, owner: int) -> None:
    first = await any_repo.add("a", owner_id=owner)
    second = await any_repo.add("b", owner_id=owner)

    assert second.id > first.id
    assert first.done is False
    assert (first.title, second.title) == ("a", "b")


async def test_get_returns_added_task(any_repo: TaskRepository, owner: int) -> None:
    task = await any_repo.add("x", owner_id=owner)

    assert await any_repo.get(task.id, owner_id=owner) == task


async def test_get_missing_raises_not_found(any_repo: TaskRepository, owner: int) -> None:
    with pytest.raises(NotFoundError) as exc:
        await any_repo.get(MISSING_ID, owner_id=owner)

    assert exc.value.entity_id == MISSING_ID


async def test_update_changes_only_given_fields(any_repo: TaskRepository, owner: int) -> None:
    task = await any_repo.add("keep", owner_id=owner)

    updated = await any_repo.update(task.id, {"done": True}, owner_id=owner)

    assert updated == Task(id=task.id, title="keep", done=True)
    assert await any_repo.get(task.id, owner_id=owner) == updated


async def test_update_missing_raises_not_found(any_repo: TaskRepository, owner: int) -> None:
    with pytest.raises(NotFoundError):
        await any_repo.update(MISSING_ID, {"done": True}, owner_id=owner)


async def test_delete_removes_task_then_raises(any_repo: TaskRepository, owner: int) -> None:
    task = await any_repo.add("x", owner_id=owner)

    await any_repo.delete(task.id, owner_id=owner)

    with pytest.raises(NotFoundError):
        await any_repo.delete(task.id, owner_id=owner)
    assert await any_repo.list_tasks(owner_id=owner) == []


async def test_ids_are_not_reused_after_delete(any_repo: TaskRepository, owner: int) -> None:
    first = await any_repo.add("a", owner_id=owner)
    await any_repo.delete(first.id, owner_id=owner)

    assert (await any_repo.add("b", owner_id=owner)).id > first.id


async def test_list_filters_and_paginates(any_repo: TaskRepository, owner: int) -> None:
    tasks = [await any_repo.add(f"t{i}", owner_id=owner) for i in range(4)]
    await any_repo.update(tasks[1].id, {"done": True}, owner_id=owner)

    done = await any_repo.list_tasks(owner_id=owner, done=True)
    assert [t.id for t in done] == [tasks[1].id]
    page = await any_repo.list_tasks(owner_id=owner, limit=2, offset=1)
    assert [t.id for t in page] == [tasks[1].id, tasks[2].id]


# --- Ізоляція власників: чужа задача для методів «не існує» ---


async def test_list_returns_only_own_tasks(any_repo: TaskRepository, owners: Owners) -> None:
    mine = await any_repo.add("mine", owner_id=owners.a)
    theirs = await any_repo.add("theirs", owner_id=owners.b)

    assert await any_repo.list_tasks(owner_id=owners.a) == [mine]
    assert await any_repo.list_tasks(owner_id=owners.b) == [theirs]


async def test_pagination_counts_only_own_tasks(any_repo: TaskRepository, owners: Owners) -> None:
    # Задачі двох власників перемішані: зміщення й ліміт мають рахуватися лише по своїх
    mine: list[Task] = []
    for i in range(3):
        mine.append(await any_repo.add(f"mine {i}", owner_id=owners.a))
        await any_repo.add(f"theirs {i}", owner_id=owners.b)

    page = await any_repo.list_tasks(owner_id=owners.a, limit=2, offset=1)

    assert [t.id for t in page] == [mine[1].id, mine[2].id]


async def test_get_foreign_task_raises_same_not_found_as_missing(
    any_repo: TaskRepository, owners: Owners
) -> None:
    task = await any_repo.add("secret", owner_id=owners.a)

    with pytest.raises(NotFoundError) as foreign:
        await any_repo.get(task.id, owner_id=owners.b)
    with pytest.raises(NotFoundError) as missing:
        await any_repo.get(MISSING_ID, owner_id=owners.b)

    # Та сама помилка тієї самої форми: не видно, що задача існує
    assert type(foreign.value) is type(missing.value)
    assert foreign.value.entity == missing.value.entity == "Task"
    assert foreign.value.entity_id == task.id


async def test_update_foreign_task_raises_and_changes_nothing(
    any_repo: TaskRepository, owners: Owners
) -> None:
    task = await any_repo.add("secret", owner_id=owners.a)

    with pytest.raises(NotFoundError):
        await any_repo.update(task.id, {"title": "hacked", "done": True}, owner_id=owners.b)

    assert await any_repo.get(task.id, owner_id=owners.a) == task


async def test_delete_foreign_task_raises_and_keeps_it(
    any_repo: TaskRepository, owners: Owners
) -> None:
    task = await any_repo.add("secret", owner_id=owners.a)

    with pytest.raises(NotFoundError):
        await any_repo.delete(task.id, owner_id=owners.b)

    assert await any_repo.get(task.id, owner_id=owners.a) == task


METHOD_CALLS: list[tuple[str, tuple[Any, ...]]] = [
    ("list_tasks", ()),
    ("get", (1,)),
    ("add", ("title",)),
    ("update", (1, {})),
    ("delete", (1,)),
]


@pytest.mark.parametrize(("method", "args"), METHOD_CALLS)
async def test_owner_id_is_required_for_every_method(
    any_repo: TaskRepository, method: str, args: tuple[Any, ...]
) -> None:
    # Запобіжник від повернення owner_id=None за замовчуванням: це відтворило б ту саму дірку
    with pytest.raises(TypeError, match="owner_id"):
        await getattr(any_repo, method)(*args)


# --- Лише для InMemory: конструктор із початковими даними є особливістю реалізації ---
async def test_in_memory_next_id_continues_after_seed() -> None:
    repo = InMemoryTaskRepository([(5, Task(id=7, title="seed"))])

    assert (await repo.add("new", owner_id=5)).id == 8


async def test_in_memory_seed_keeps_owner() -> None:
    repo = InMemoryTaskRepository([(5, Task(id=7, title="seed"))])

    assert (await repo.get(7, owner_id=5)).title == "seed"
    with pytest.raises(NotFoundError):
        await repo.get(7, owner_id=6)


# --- Лише для Postgres: обмеження бази, яких in-memory не має ---
@pytest.mark.parametrize("title", [" ", "", "   "])
async def test_postgres_check_rejects_blank_title(
    db_session: AsyncSession, postgres_owners: Owners, title: str
) -> None:
    """Пряма вставка в обхід Pydantic: останній рубіж ловить саме CHECK title_not_empty."""
    db_session.add(TaskRow(title=title, owner_id=postgres_owners.a))

    with pytest.raises(IntegrityError) as exc:
        await db_session.flush()

    # Ім'я з naming_convention: ck_<таблиця>_<constraint_name>
    assert "ck_tasks_title_not_empty" in str(exc.value)


async def test_postgres_rejects_task_with_nonexistent_owner(db_session: AsyncSession) -> None:
    db_session.add(TaskRow(title="orphan", owner_id=MISSING_ID))

    with pytest.raises(IntegrityError) as exc:
        await db_session.flush()

    assert "fk_tasks_owner_id_users" in str(exc.value)


async def test_postgres_deleting_user_cascades_to_their_tasks(
    db_session: AsyncSession, postgres_repo: PostgresTaskRepository, postgres_owners: Owners
) -> None:
    await postgres_repo.add("a1", owner_id=postgres_owners.a)
    kept = await postgres_repo.add("b1", owner_id=postgres_owners.b)

    await db_session.execute(delete(UserRow).where(UserRow.id == postgres_owners.a))

    assert await postgres_repo.list_tasks(owner_id=postgres_owners.a) == []
    assert await postgres_repo.list_tasks(owner_id=postgres_owners.b) == [kept]
