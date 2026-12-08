"""Окрема база для тестів міграцій на даних: накочується до заданої ревізії."""

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parent.parent


def run_alembic_sync(url: URL, action: str, revision: str) -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["sqlalchemy_url"] = url.render_as_string(hide_password=False)
    cfg.attributes["configure_logger"] = False
    getattr(command, action)(cfg, revision)


class MigrationDb:
    def __init__(self, url: URL) -> None:
        self.url = url
        self._engines: list[AsyncEngine] = []

    async def alembic(self, action: str, revision: str) -> None:
        # Alembic сам викликає asyncio.run, а ми вже в циклі подій: окремий потік
        await asyncio.to_thread(run_alembic_sync, self.url, action, revision)

    async def start(self, revision: str) -> AsyncEngine:
        """Накочує схему до ревізії (до міграції, яку тестуємо) і віддає engine."""
        await self.alembic("upgrade", revision)
        engine = create_async_engine(self.url, poolclass=NullPool)
        self._engines.append(engine)
        return engine

    async def dispose(self) -> None:
        for engine in self._engines:
            await engine.dispose()
