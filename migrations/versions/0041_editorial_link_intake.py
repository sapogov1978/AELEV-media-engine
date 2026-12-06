"""Принимает материалы Telegram по ссылке из веб-интерфейса."""

import sqlalchemy as sa
from alembic import op

revision = "0041_editorial_link_intake"
down_revision = "0040_fact_citation_choice"
branch_labels = None
depends_on = None

_TABLE = "editorial_forwarded_posts"
_INDEX = "ix_editorial_forwarded_posts_url_date"


def upgrade() -> None:
    op.alter_column(_TABLE, "delivery_id", existing_type=sa.BigInteger(), nullable=True)
    op.create_index(_INDEX, _TABLE, ["url", "published_at"])


def downgrade() -> None:
    op.alter_column(_TABLE, "delivery_id", existing_type=sa.BigInteger(), nullable=False)
    op.drop_index(_INDEX, table_name=_TABLE)
