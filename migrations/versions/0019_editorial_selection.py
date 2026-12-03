"""Сохраняет решения автоматического отбора по точным ревизиям внешних источников."""

import sqlalchemy as sa
from alembic import op

revision = "0019_editorial_selection"
down_revision = "0018_editorial_images"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "editorial_selections",
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("topic", sa.String(160), nullable=True),
        sa.Column("reason", sa.String(300), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "policy_version > 0 AND length(reason) BETWEEN 1 AND 300",
            name="ck_editorial_selections_result",
        ),
        sa.ForeignKeyConstraint(["revision_id"], ["source_revisions.id"]),
        sa.PrimaryKeyConstraint("revision_id", "policy_version"),
    )


def downgrade() -> None:
    op.drop_table("editorial_selections")
