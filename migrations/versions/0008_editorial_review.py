"""История фактчекинга и редакторских решений для точных ревизий."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008_editorial_review"
down_revision = "0007_editorial_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "editorial_fact_check_reports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("draft_id", sa.Uuid(), nullable=False),
        sa.Column("revision_id", sa.Uuid(), nullable=False),
        sa.Column("verdict", sa.String(8), nullable=False),
        sa.Column("findings", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["draft_id", "revision_id"],
            ["editorial_draft_revisions.draft_id", "editorial_draft_revisions.id"],
            name="fk_editorial_fact_check_reports_revision",
        ),
        sa.CheckConstraint(
            "verdict IN ('passed', 'warning', 'failed')",
            name="ck_editorial_fact_check_reports_verdict",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(findings) = 'array'", name="ck_editorial_fact_check_reports_findings"
        ),
    )
    op.create_index(
        "ix_editorial_fact_check_reports_revision_created",
        "editorial_fact_check_reports",
        ["draft_id", "revision_id", "created_at", "id"],
    )
    op.create_index(
        "ix_editorial_fact_check_reports_created",
        "editorial_fact_check_reports",
        ["draft_id", "created_at", "id"],
    )
    op.create_table(
        "editorial_reviews",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), nullable=False),
        sa.Column("draft_version", sa.Integer(), nullable=False),
        sa.Column("editor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("decision", sa.String(8), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("revision_ids", JSONB(), nullable=False),
        sa.Column("report_ids", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("draft_version > 0", name="ck_editorial_reviews_draft_version"),
        sa.CheckConstraint(
            "decision IN ('accepted', 'rejected')", name="ck_editorial_reviews_decision"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(revision_ids) = 'array' AND revision_ids <> '[]'::jsonb",
            name="ck_editorial_reviews_revision_ids",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(report_ids) = 'array'", name="ck_editorial_reviews_report_ids"
        ),
    )
    op.create_index(
        "ix_editorial_reviews_version_created",
        "editorial_reviews",
        ["draft_id", "draft_version", "created_at", "id"],
    )
    op.create_index(
        "ix_editorial_reviews_created", "editorial_reviews", ["draft_id", "created_at", "id"]
    )


def downgrade() -> None:
    op.drop_table("editorial_reviews")
    op.drop_table("editorial_fact_check_reports")
