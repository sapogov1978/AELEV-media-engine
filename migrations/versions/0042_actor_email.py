"""Хранит email учётной записи."""

import sqlalchemy as sa
from alembic import op

revision = "0042_actor_email"
down_revision = "0041_editorial_link_intake"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("actors", sa.Column("email", sa.String(254)))
    op.create_unique_constraint("uq_actors_email", "actors", ["email"])
    op.create_table(
        "telegram_access_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("telegram_user_id", sa.BigInteger(), nullable=False, unique=True),
        sa.Column("display_name", sa.String(160), nullable=False),
        sa.Column("username", sa.String(32)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("telegram_access_requests")
    op.drop_constraint("uq_actors_email", "actors", type_="unique")
    op.drop_column("actors", "email")
