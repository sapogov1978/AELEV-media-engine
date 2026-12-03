"""Сохраняет состояние защиты сообщения Telegram в наблюдаемой ревизии."""

import sqlalchemy as sa
from alembic import op

revision = "0012_telegram_protected_content"
down_revision = "0011_int05_tick_batches"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "source_revisions", sa.Column("telegram_protected_content", sa.Boolean(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("source_revisions", "telegram_protected_content")
