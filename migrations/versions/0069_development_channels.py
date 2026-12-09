"""Каналы, которые редактор исключил для отдельной новости разработки."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0069_development_channels"
down_revision = "0068_delivery_rejection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "editorial_drafts",
        sa.Column(
            "excluded_development_channels",
            ARRAY(sa.Uuid()),
            server_default=sa.text("'{}'::uuid[]"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("editorial_drafts", "excluded_development_channels")
