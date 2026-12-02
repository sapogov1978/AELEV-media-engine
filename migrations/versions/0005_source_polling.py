"""Сохранение связи источника с последним плановым опросом."""

import sqlalchemy as sa
from alembic import op

revision = "0005_source_polling"
down_revision = "0004_source_registry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sources", sa.Column("poll_job_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_sources_poll_job", "sources", "jobs", ["poll_job_id"], ["id"], ondelete="SET NULL"
    )


def downgrade() -> None:
    op.drop_constraint("fk_sources_poll_job", "sources", type_="foreignkey")
    op.drop_column("sources", "poll_job_id")
