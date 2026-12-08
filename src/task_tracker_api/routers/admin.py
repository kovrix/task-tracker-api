from typing import Annotated

from fastapi import APIRouter, Depends, Query

from task_tracker_api.deps import (
    FORBIDDEN_RESPONSE,
    RATE_LIMITED_RESPONSE,
    UNAUTHORIZED_RESPONSE,
    UserRepoDep,
    require_admin,
)
from task_tracker_api.models import User

# Залежність на рівні роутера: кожен майбутній маршрут /admin/* захищений за замовчуванням,
# забути require_admin в окремому ендпоінті не вийде.
router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
    responses={**UNAUTHORIZED_RESPONSE, **FORBIDDEN_RESPONSE, **RATE_LIMITED_RESPONSE},
)


@router.get("/users", response_model=list[User])
async def list_users(
    repo: UserRepoDep,
    limit: Annotated[int, Query(ge=1, le=100, description="Максимум користувачів")] = 50,
    offset: Annotated[int, Query(ge=0, description="Пропустити перших N")] = 0,
) -> list[User]:
    users = await repo.list_users(limit=limit, offset=offset)
    # Явне приведення: hashed_password не має потрапити у відповідь
    return [User.model_validate(u, from_attributes=True) for u in users]
