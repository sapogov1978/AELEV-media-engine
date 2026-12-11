"""Сохранить ID вложения между запусками очереди публикаций."""

import sqlalchemy as sa
from alembic import op

revision = "0072_prepared_media_reference"
down_revision = "0071_retire_whapi"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "publication_automatic_attempts",
        sa.Column("prepared_media_reference", sa.String(length=512), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("publication_automatic_attempts", "prepared_media_reference")
