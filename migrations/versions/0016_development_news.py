"""Очередь и решения подготовки новостей разработки."""

import sqlalchemy as sa
from alembic import op

revision = "0016_development_news"
down_revision = "0015_editorial_titles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "editorial_development_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "source_revision_id",
            sa.Uuid(),
            sa.ForeignKey("source_revisions.id"),
            unique=True,
            nullable=False,
        ),
        sa.Column("source_url", sa.String(2048), nullable=False),
        sa.Column("source_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id"), unique=True, nullable=False),
        sa.Column("language", sa.String(8), nullable=False),
        sa.Column("automatic", sa.Boolean(), nullable=False),
        sa.Column("decision", sa.String(20)),
        sa.Column("policy_version", sa.Integer()),
        sa.Column("evidence_digest", sa.String(64)),
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id")),
        sa.CheckConstraint(
            "decision IN ('draft_created', 'technical_only', 'unconfirmed_impact', "
            "'unavailable', 'already_prepared')",
            name="ck_development_proposals_decision",
        ),
        sa.CheckConstraint(
            "COALESCE(decision IN ('draft_created', 'already_prepared'), FALSE) = "
            "(draft_id IS NOT NULL) AND COALESCE(decision = 'draft_created', FALSE) = "
            "(evidence_digest IS NOT NULL)",
            name="ck_development_proposals_evidence",
        ),
    )


def downgrade() -> None:
    op.drop_table("editorial_development_proposals")
