"""add users role

Додає users.role (user | admin), NOT NULL, за замовчуванням 'user', із CHECK.

Тут, на відміну від tasks.owner_id, один крок безпечний і на непорожній таблиці: у колонки є
правильне значення за замовчуванням ('user'), яке отримують наявні рядки. Напівзаповнювати
нічого не треба.

Міграція НІКОМУ не призначає admin: адміном за замовчуванням не буває ніхто, а через API
роль не встановлюється (UserCreate її не приймає). Першого адміна призначають вручну:

    UPDATE users SET role = 'admin' WHERE email = 'you@example.com';

Revision ID: 39e9ac5d422a
Revises: 3f474b1b1b8e
Create Date: 2026-12-04 15:02:18.421531

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '39e9ac5d422a'
down_revision: Union[str, Sequence[str], None] = '3f474b1b1b8e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # server_default заповнює наявні рядки значенням 'user'
    op.add_column(
        "users", sa.Column("role", sa.String(length=20), server_default="user", nullable=False)
    )
    # Alembic autogenerate CHECK-обмеження не порівнює, тож додаємо вручну
    op.create_check_constraint(op.f("ck_users_role_valid"), "users", "role IN ('user', 'admin')")


def downgrade() -> None:
    """Downgrade schema. Втрачає призначені ролі: усі знову стануть звичайними користувачами."""
    op.drop_constraint(op.f("ck_users_role_valid"), "users", type_="check")
    op.drop_column("users", "role")
