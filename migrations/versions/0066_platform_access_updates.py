"""Сохранение запросов выпуска при подключении доступа к тому же аккаунту."""

import sqlalchemy as sa
from alembic import op

revision = "0066_platform_access_updates"
down_revision = "0065_own_draft_removal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "publication_platforms",
        sa.Column("access_only_updates", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "ck_publication_platform_access_only_updates",
        "publication_platforms",
        "access_only_updates >= 0 AND access_only_updates < version",
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE publication_platforms, publication_own_requests IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM publication_own_requests AS r
                JOIN publication_selections AS s ON s.draft_id = r.draft_id
                JOIN publication_platforms AS p ON p.id = ANY(s.platform_ids)
                WHERE r.approval_id IS NULL AND p.access_only_updates > 0
            ) THEN
                RAISE EXCEPTION 'Сначала завершите выпуски, ожидающие перевода';
            END IF;
        END $$;
    """)
    op.drop_constraint("ck_publication_platform_access_only_updates", "publication_platforms")
    op.drop_column("publication_platforms", "access_only_updates")
