"""Разрешает отключённое языковое назначение до подключения аккаунта."""

import sqlalchemy as sa
from alembic import op

revision = "0030_optional_destination_url"
down_revision = "0029_provider_post_identity"
branch_labels = None
depends_on = None

_TABLE = "publication_destinations"
_CHECK = "ck_publication_destination_enabled_url"


def upgrade() -> None:
    op.create_check_constraint(_CHECK, _TABLE, "NOT enabled OR url IS NOT NULL")
    op.alter_column(_TABLE, "url", existing_type=sa.String(2048), nullable=True)


def downgrade() -> None:
    op.execute("LOCK TABLE publication_destinations IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_destinations WHERE url IS NULL) THEN
                RAISE EXCEPTION 'Нельзя откатить схему с языковыми назначениями без адреса';
            END IF;
        END
        $$;
        """
    )
    op.alter_column(_TABLE, "url", existing_type=sa.String(2048), nullable=False)
    op.drop_constraint(_CHECK, _TABLE, type_="check")
