"""Различает идентификатор проверенного поста и идентификатор попытки."""

import sqlalchemy as sa
from alembic import op

revision = "0029_provider_post_identity"
down_revision = "0028_automatic_route_selection"
branch_labels = None
depends_on = None

_TABLE = "publication_automatic_attempts"
_INDEX = "uq_automatic_attempt_provider_post"
_CHECK = "ck_automatic_attempt_provider_post"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("provider_post_id", sa.String(128)))
    op.execute(
        """
        UPDATE publication_automatic_attempts
        SET provider_post_id = split_part(provider_reference, ':', 4)
        WHERE adapter_key = 'mastodon' AND state = 'published'
          AND provider_reference = 'mastodon:v1:' || id::text || ':'
              || split_part(provider_reference, ':', 4)
          AND split_part(provider_reference, ':', 4) ~ '^[A-Za-z0-9_-]{1,128}$'
        """
    )
    op.create_check_constraint(_CHECK, _TABLE, "provider_post_id IS NULL OR state = 'published'")
    op.create_index(
        _INDEX,
        _TABLE,
        ["destination_url_digest", "adapter_key", "provider_post_id"],
        unique=True,
        postgresql_where=sa.text("provider_post_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE publication_automatic_attempts IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM publication_automatic_attempts WHERE provider_post_id IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Нельзя удалить сохранённые идентификаторы постов';
            END IF;
        END
        $$;
        """
    )
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "provider_post_id")
