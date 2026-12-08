"""Короткий текст поста для выбранного назначения."""

import sqlalchemy as sa
from alembic import op

revision = "0063_publication_variants"
down_revision = "0062_development_daily_limit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publication_variants",
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), nullable=False),
        sa.Column(
            "destination_id",
            sa.Uuid(),
            sa.ForeignKey("publication_destinations.id"),
            nullable=False,
        ),
        sa.Column("title", sa.Text()),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("approved_by", sa.Uuid(), sa.ForeignKey("actors.id")),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE publication_variants IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM publication_variants) THEN
                RAISE EXCEPTION 'Сохранённые варианты публикаций препятствуют откату миграции';
            END IF;
        END $$;
    """)
    op.drop_table("publication_variants")
