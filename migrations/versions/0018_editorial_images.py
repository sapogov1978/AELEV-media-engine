"""Приватные изображения собственных постов с сохранением прежних вложений."""

import sqlalchemy as sa
from alembic import op

revision = "0018_editorial_images"
down_revision = "0017_publication_targets"
branch_labels = None
depends_on = None

_TABLE = "editorial_draft_images"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), nullable=False),
        sa.Column("author_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("media_type", sa.String(10), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("draft_version", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "media_type IN ('image/png', 'image/jpeg')", name="ck_editorial_image_type"
        ),
        sa.CheckConstraint("size BETWEEN 1 AND 5242880", name="ck_editorial_image_size"),
        sa.CheckConstraint("draft_version > 1", name="ck_editorial_image_version"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_editorial_image_digest"),
    )
    op.create_index("ix_editorial_images_draft", _TABLE, ["draft_id"])
    op.create_index(
        "uq_editorial_images_current",
        _TABLE,
        ["draft_id"],
        unique=True,
        postgresql_where=sa.text("active"),
    )

    op.add_column("publication_approvals", sa.Column("image_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_publication_approvals_image", "publication_approvals", _TABLE, ["image_id"], ["id"]
    )


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_draft_images IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM editorial_draft_images) THEN
                RAISE EXCEPTION 'Нельзя убрать сохранённые вложения';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(
        "fk_publication_approvals_image", "publication_approvals", type_="foreignkey"
    )
    op.drop_column("publication_approvals", "image_id")
    op.drop_table(_TABLE)
