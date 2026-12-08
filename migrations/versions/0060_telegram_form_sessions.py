"""Привязка сессии формы к пользователю Telegram."""

import sqlalchemy as sa
from alembic import op

revision = "0060_telegram_form_sessions"
down_revision = "0059_environment_installation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("web_sessions", sa.Column("telegram_user_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("web_sessions", "telegram_user_id")
