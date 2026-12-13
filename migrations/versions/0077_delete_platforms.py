"""Удаление площадки с сохранением истории публикаций."""

import sqlalchemy as sa
from alembic import op

revision = "0077_delete_platforms"
down_revision = "0076_five_draft_tags"
branch_labels = None
depends_on = None

_TABLE = "publication_platforms"
_UNIQUE = "uq_publication_platform_name"
_CHECK = "ck_publication_deleted_platform_disabled"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(_CHECK, _TABLE, "deleted_at IS NULL OR NOT enabled")
    op.drop_constraint(_UNIQUE, _TABLE, type_="unique")
    op.create_index(
        _UNIQUE, _TABLE, ["name"], unique=True, postgresql_where=sa.text("deleted_at IS NULL")
    )


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM publication_platforms WHERE deleted_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Откат вернёт удалённые площадки в реестр. Операция отменена.';
            END IF;
        END $$;
    """)
    op.drop_index(_UNIQUE, table_name=_TABLE)
    op.create_unique_constraint(_UNIQUE, _TABLE, ["name"])
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "deleted_at")
