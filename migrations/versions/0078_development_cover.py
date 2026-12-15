"""Общая обложка для новостей разработки."""

import sqlalchemy as sa
from alembic import op

revision = "0078_development_cover"
down_revision = "0077_delete_platforms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "editorial_development_cover",
        sa.Column("id", sa.Boolean(), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64)),
        sa.Column("size", sa.Integer()),
        sa.Column("author_id", sa.Uuid(), sa.ForeignKey("actors.id")),
        sa.CheckConstraint("id", name="ck_development_cover_singleton"),
        sa.CheckConstraint(
            "(version = 0 AND sha256 IS NULL AND size IS NULL AND author_id IS NULL) OR "
            "(version > 0 AND sha256 IS NOT NULL AND sha256 ~ '^[0-9a-f]{64}$' "
            "AND size IS NOT NULL AND size BETWEEN 1 AND 1000000 AND author_id IS NOT NULL)",
            name="ck_development_cover_content",
        ),
    )
    op.execute("INSERT INTO editorial_development_cover (id, version) VALUES (true, 0)")
    op.add_column(
        "editorial_draft_images",
        sa.Column("shared_cover", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM editorial_development_cover WHERE version > 0)
                OR EXISTS (SELECT FROM editorial_draft_images WHERE shared_cover) THEN
                RAISE EXCEPTION 'Откат удалит ссылки на обложку новостей. Операция отменена.';
            END IF;
        END $$;
    """)
    op.drop_column("editorial_draft_images", "shared_cover")
    op.drop_table("editorial_development_cover")
