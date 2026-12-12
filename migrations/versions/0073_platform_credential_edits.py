"""Учесть изменения доступа отдельных языков в версии настроек площадки."""

import sqlalchemy as sa
from alembic import op

revision = "0073_platform_credential_edits"
down_revision = "0072_prepared_media_reference"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "publication_platforms",
        sa.Column("credential_edits", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("publication_platforms", "credential_edits")
