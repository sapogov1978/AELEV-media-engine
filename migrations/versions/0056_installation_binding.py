"""Привязка базы к установке."""

import sqlalchemy as sa
from alembic import op

revision = "0056_installation_binding"
down_revision = "0055_ranked_external_release"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "installation_bindings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("identity", sa.Uuid(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("installation_bindings")
