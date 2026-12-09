from fastapi import APIRouter, BackgroundTasks, Depends, status

from task_tracker_api.deps import (
    RATE_LIMITED_RESPONSE,
    UNAUTHORIZED_RESPONSE,
    UNAVAILABLE_RESPONSE,
    CurrentUser,
    TaskQueueDep,
    UserRepoDep,
    limit_register,
)
from task_tracker_api.models import User, UserCreate
from task_tracker_api.security import hash_password

router = APIRouter(prefix="/users", tags=["users"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=User,
    dependencies=[Depends(limit_register)],
    responses=RATE_LIMITED_RESPONSE | UNAVAILABLE_RESPONSE,
)
async def register_user(
    payload: UserCreate,
    repo: UserRepoDep,
    queue: TaskQueueDep,
    background_tasks: BackgroundTasks,
) -> User:
    hashed = await hash_password(payload.password.get_secret_value())
    created = await repo.add(payload.email, hashed)
    # Рішення: ставимо задачу ПІСЛЯ коміту, а не outbox (див. test_commit_race.py).
    # До коміту не можна: воркер опитує чергу щомілісекунди й отримав би «користувача не існує»
    # (гонка), а при відкаті було б ще й «лист неіснуючому». BackgroundTasks виконуються після
    # відповіді, а SessionDep(scope="function") комітить ДО відправки відповіді, тож порядок
    # гарантований: коміт, потім постановка. Ціна: якщо процес помре між комітом і постановкою
    # чи Redis тоді лежить, лист втрачено (є лог). Для вітального листа це прийнятно; для
    # критичних подій (оплата, рахунок) потрібен transactional outbox: запис про задачу в тій
    # самій транзакції, що й користувач, і окремий процес, що його пересилає в чергу.
    background_tasks.add_task(queue.enqueue_welcome_email, created.id)
    # Явне приведення: у відповідь не може потрапити hashed_password
    return User.model_validate(created, from_attributes=True)


# Оголошено до можливих "/{user_id}", щоб "me" не сприймався як id
@router.get("/me", response_model=User, responses=UNAUTHORIZED_RESPONSE | RATE_LIMITED_RESPONSE)
async def read_current_user(current_user: CurrentUser) -> User:
    return current_user
