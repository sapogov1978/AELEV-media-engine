"""Причина отказа для каждой языковой версии публикации."""

import sqlalchemy as sa
from alembic import op

revision = "0068_delivery_rejection"
down_revision = "0067_control_rejection"
branch_labels = None
depends_on = None

_TABLES = ("publication_automatic_attempts", "publication_automatic_observations")


def upgrade() -> None:
    op.add_column(_TABLES[0], sa.Column("retry_not_before", sa.DateTime(timezone=True)))
    for table in _TABLES:
        op.add_column(table, sa.Column("rejection", sa.String(32)))


def downgrade() -> None:
    op.drop_column(_TABLES[0], "retry_not_before")
    for table in _TABLES:
        op.drop_column(table, "rejection")
