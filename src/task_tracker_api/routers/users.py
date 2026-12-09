from fastapi import APIRouter, Depends, status

from task_tracker_api.deps import (
    RATE_LIMITED_RESPONSE,
    UNAUTHORIZED_RESPONSE,
    UNAVAILABLE_RESPONSE,
    CurrentUser,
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
async def register_user(payload: UserCreate, repo: UserRepoDep) -> User:
    hashed = await hash_password(payload.password.get_secret_value())
    created = await repo.add(payload.email, hashed)
    # Явне приведення: у відповідь не може потрапити hashed_password
    return User.model_validate(created, from_attributes=True)


# Оголошено до можливих "/{user_id}", щоб "me" не сприймався як id
@router.get("/me", response_model=User, responses=UNAUTHORIZED_RESPONSE | RATE_LIMITED_RESPONSE)
async def read_current_user(current_user: CurrentUser) -> User:
    return current_user
