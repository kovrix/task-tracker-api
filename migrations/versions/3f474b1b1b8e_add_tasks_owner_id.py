"""add tasks owner_id

Додає tasks.owner_id NOT NULL (FK на users.id ON DELETE CASCADE, індекс).

Написано вручну, не autogenerate: autogenerate видав би один add_column(nullable=False),
який проходить на порожній базі (так будуються тестові бази), але падає на базі з даними:
«column owner_id contains null values». Порядок безпечний для непорожньої таблиці:
  1. колонка nullable;  2. заповнення старих рядків;  3. NOT NULL;  4. FK та індекс.

Рішення щодо старих рядків: усі належать найранішому користувачу (min(id)): у
особистому трекері це власник інстансу. Нічого не видаляємо мовчки. Якщо задачі є,
а користувачів немає, власника призначити нікому, і міграція зупиняється з поясненням.

Downgrade видаляє колонку: інформація про власників задач втрачається безповоротно.

Revision ID: 3f474b1b1b8e
Revises: 83daddfd72ce
Create Date: 2026-12-04 14:20:05.943562

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3f474b1b1b8e'
down_revision: Union[str, Sequence[str], None] = '83daddfd72ce'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()

    # 1. Колонка nullable: наявні рядки отримують NULL, нічого не ламається
    op.add_column("tasks", sa.Column("owner_id", sa.Integer(), nullable=True))

    # 2. Старі рядки: призначаємо найранішому користувачу або зупиняємось із поясненням
    orphans = bind.execute(sa.text("SELECT count(*) FROM tasks WHERE owner_id IS NULL")).scalar_one()
    if orphans:
        owner_id = bind.execute(sa.text("SELECT min(id) FROM users")).scalar_one()
        if owner_id is None:
            raise RuntimeError(
                f"У tasks є {orphans} рядків без власника, але таблиця users порожня: "
                "призначити власника нікому. Створіть користувача (POST /users) і повторіть, "
                "або видаліть ці задачі свідомо."
            )
        bind.execute(
            sa.text("UPDATE tasks SET owner_id = :owner_id WHERE owner_id IS NULL"),
            {"owner_id": owner_id},
        )

    # 3. Тепер NULL немає, можна забороняти
    op.alter_column("tasks", "owner_id", nullable=False)

    # 4. FK та індекс: FK сам не індексується, а кожен запит іде з WHERE owner_id = ...
    op.create_foreign_key(
        op.f("fk_tasks_owner_id_users"), "tasks", "users", ["owner_id"], ["id"], ondelete="CASCADE"
    )
    op.create_index(op.f("ix_tasks_owner_id"), "tasks", ["owner_id"])


def downgrade() -> None:
    """Downgrade schema. Втрачає інформацію про власників задач."""
    op.drop_index(op.f("ix_tasks_owner_id"), table_name="tasks")
    op.drop_constraint(op.f("fk_tasks_owner_id_users"), "tasks", type_="foreignkey")
    op.drop_column("tasks", "owner_id")
