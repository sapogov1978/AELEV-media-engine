"""Хранит имя пользователя Telegram для приглашений."""

import sqlalchemy as sa
from alembic import op

revision = "0043_actor_telegram_username"
down_revision = "0042_actor_email"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("actors", sa.Column("telegram_username", sa.String(32)))


def downgrade() -> None:
    op.drop_column("actors", "telegram_username")
