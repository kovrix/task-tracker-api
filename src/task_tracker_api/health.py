"""Проби залежностей для /health. Лише факт «відповідає чи ні»: причини йдуть у лог, не клієнту."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from task_tracker_api import db

logger = logging.getLogger(__name__)

# Окремий короткий таймаут на кожну пробу: повільна залежність не повинна підвішувати /health
PROBE_TIMEOUT_SECONDS = 1.0

Probe = Callable[[], Awaitable[bool]]
CheckStatus = Literal["ok", "down"]


class HealthResponse(BaseModel):
    """ok: усе працює; degraded: лежить Redis (застосунок живе, але логін і реєстрація дають
    503); down: лежить Postgres (без нього не працює нічого)."""

    status: Literal["ok", "degraded", "down"]
    checks: dict[str, CheckStatus]


async def check_postgres() -> bool:
    """SELECT 1 на справжньому з'єднанні (db.SessionLocal читаємо в момент виклику)."""
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            async with db.SessionLocal() as session:
                await session.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        logger.warning("Postgres не відповідає: %s", type(exc).__name__)
        return False
    return True


def overall(postgres: bool, redis: bool) -> HealthResponse:
    """Postgres критичний (без нього нічого не працює), Redis ні (fail-open для більшості)."""
    checks: dict[str, CheckStatus] = {
        "postgres": "ok" if postgres else "down",
        "redis": "ok" if redis else "down",
    }
    if not postgres:
        return HealthResponse(status="down", checks=checks)
    return HealthResponse(status="ok" if redis else "degraded", checks=checks)
