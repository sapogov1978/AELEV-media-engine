"""Причина отказа при контрольной отправке."""

import sqlalchemy as sa
from alembic import op

revision = "0067_control_rejection"
down_revision = "0066_platform_access_updates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("publication_control_attempts", sa.Column("rejection", sa.String(32)))


def downgrade() -> None:
    op.drop_column("publication_control_attempts", "rejection")
