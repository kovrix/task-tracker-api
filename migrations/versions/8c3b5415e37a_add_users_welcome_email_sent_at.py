"""add users welcome_email_sent_at

Додає users.welcome_email_sent_at: коли надіслано вітальний лист (NULL = ще ні). Це стан
ідемпотентності задачі send_welcome_email: повторний запуск бачить мітку й нічого не шле.

Колонка nullable без значення за замовчуванням, тож один крок безпечний і на непорожній
таблиці (PostgreSQL не переписує рядки). Наявні користувачі отримують NULL, тобто «листа не
було». Це чесно (вони його справді не отримували), а задача ставиться в чергу лише при
реєстрації, тож їм лист не піде, поки хтось явно не поставить задачу.

Revision ID: 8c3b5415e37a
Revises: 39e9ac5d422a
Create Date: 2026-12-09 13:19:05.318408

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8c3b5415e37a'
down_revision: Union[str, Sequence[str], None] = '39e9ac5d422a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('users', sa.Column('welcome_email_sent_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('users', 'welcome_email_sent_at')
