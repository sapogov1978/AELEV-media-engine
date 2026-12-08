"""Хранение настроек установки в PostgreSQL."""

import sqlalchemy as sa
from alembic import op

revision = "0057_installation_configuration"
down_revision = "0056_installation_binding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("installation_bindings", sa.Column("configuration", sa.LargeBinary()))
    op.add_column(
        "installation_bindings",
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("installation_bindings", "version")
    op.drop_column("installation_bindings", "configuration")
