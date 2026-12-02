"""Редакторские черновики и неизменяемые языковые ревизии."""

import sqlalchemy as sa
from alembic import op

revision = "0007_editorial_drafts"
down_revision = "0006_bearer_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "editorial_drafts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("language", sa.String(8), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "source_revision_id", sa.Uuid(), sa.ForeignKey("source_revisions.id"), nullable=True
        ),
        sa.Column("source_url", sa.String(2048), nullable=True),
        sa.Column("source_name", sa.String(300), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reader_impact", sa.Text(), nullable=True),
        sa.Column("attribution", sa.String(8), nullable=True),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("request_fingerprint", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("owner_id", "request_id", name="uq_editorial_drafts_request"),
        sa.CheckConstraint("version > 0", name="ck_editorial_drafts_version"),
        sa.CheckConstraint(
            "octet_length(request_fingerprint) = 32", name="ck_editorial_drafts_fingerprint"
        ),
        sa.CheckConstraint(
            "language IN ('ru', 'sr-Latn', 'en')", name="ck_editorial_drafts_language"
        ),
        sa.CheckConstraint(
            "attribution IS NULL OR attribution IN ('link', 'forward')",
            name="ck_editorial_drafts_attribution",
        ),
        sa.CheckConstraint(
            "(kind = 'own' AND source_revision_id IS NULL AND source_url IS NULL "
            "AND source_name IS NULL AND published_at IS NULL "
            "AND reader_impact IS NULL AND attribution IS NULL) OR "
            "(kind = 'external' AND source_url IS NOT NULL AND reader_impact IS NULL "
            "AND (attribution IS DISTINCT FROM 'forward' OR source_revision_id IS NOT NULL)) OR "
            "(kind = 'development' AND source_revision_id IS NOT NULL AND source_url IS NOT NULL "
            "AND reader_impact IS NOT NULL AND length(reader_impact) BETWEEN 1 AND 2000 "
            "AND attribution IS NULL)",
            name="ck_editorial_drafts_origin",
        ),
    )
    op.create_index("ix_editorial_drafts_created", "editorial_drafts", ["created_at", "id"])
    op.create_index(
        "ix_editorial_drafts_owner_created", "editorial_drafts", ["owner_id", "created_at", "id"]
    )
    op.create_table(
        "editorial_draft_revisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), nullable=False),
        sa.Column("language", sa.String(8), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("original_revision_id", sa.Uuid(), nullable=True),
        sa.Column("author_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "draft_id", "language", "number", name="uq_editorial_draft_revisions_language_number"
        ),
        sa.UniqueConstraint("draft_id", "id", name="uq_editorial_draft_revisions_draft_id"),
        sa.ForeignKeyConstraint(
            ["draft_id", "original_revision_id"],
            ["editorial_draft_revisions.draft_id", "editorial_draft_revisions.id"],
            name="fk_editorial_draft_revisions_original",
        ),
        sa.CheckConstraint(
            "original_revision_id IS NULL OR original_revision_id <> id",
            name="ck_editorial_draft_revisions_original",
        ),
        sa.CheckConstraint("number > 0", name="ck_editorial_draft_revisions_number"),
        sa.CheckConstraint(
            "language IN ('ru', 'sr-Latn', 'en')", name="ck_editorial_draft_revisions_language"
        ),
        sa.CheckConstraint(
            "length(text) BETWEEN 1 AND 100000", name="ck_editorial_draft_revisions_text"
        ),
    )
    op.create_index(
        "ix_editorial_draft_revisions_created",
        "editorial_draft_revisions",
        ["draft_id", "created_at", "id"],
    )


def downgrade() -> None:
    op.drop_table("editorial_draft_revisions")
    op.drop_table("editorial_drafts")
