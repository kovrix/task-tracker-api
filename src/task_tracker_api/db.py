# db.py
from collections.abc import AsyncGenerator
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, MetaData, String, func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from task_tracker_api.models import Role
from task_tracker_api.settings import get_settings


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    # lazy="raise": незавантажене звернення до project.tasks кидає виняток замість прихованого
    # запиту (захист від N+1). Завантажувати явно: selectinload(Project.tasks)
    tasks: Mapped[list[TaskRow]] = relationship(back_populates="project", lazy="raise")


class TaskRow(Base):
    __tablename__ = "tasks"
    __table_args__ = (CheckConstraint("length(trim(title)) > 0", name="title_not_empty"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    done: Mapped[bool] = mapped_column(default=False, server_default="false")
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), index=True
    )
    project: Mapped[Project | None] = relationship(back_populates="tasks")
    # CASCADE: задачі особисті, тож видалення користувача (стирання даних) прибирає й їх.
    # RESTRICT блокував би видалення акаунта, а SET NULL неможливий через NOT NULL.
    # Індекс потрібен, бо кожен запит іде з WHERE owner_id = ... (FK сам не індексується).
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserRow(Base):
    __tablename__ = "users"
    __table_args__ = (
        # Роль не з переліку Role база не прийме, навіть якщо код помилиться
        CheckConstraint(
            "role IN (" + ", ".join(f"'{r.value}'" for r in Role) + ")", name="role_valid"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")
    # Рядок, а не native enum: додати роль = змінити CHECK, без ALTER TYPE. Новий користувач
    # завжди USER; зробити адміном можна лише вручну (див. міграцію add users role).
    role: Mapped[str] = mapped_column(String(20), server_default=Role.USER.value)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # NULL: вітальний лист ще не надіслано. Стан ідемпотентності задачі send_welcome_email:
    # живе в базі, а не в Redis, бо має пережити очищення черги й перезапуски.
    welcome_email_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


engine = create_async_engine(get_settings().database_url.get_secret_value(), pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncGenerator[AsyncSession]:
    """Одна сесія й одна транзакція на запит: коміт після успіху, відкат при винятку.

    Репозиторій лише робить flush. У ендпоінтах використовувати deps.SessionDep, а не
    голий Depends(get_session): лише з scope="function" коміт відбувається ДО відправки
    відповіді, а не після неї.
    """
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
