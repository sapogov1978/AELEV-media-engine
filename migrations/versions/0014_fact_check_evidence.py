"""Сохраняет снимки доказательств автоматической проверки фактов."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0014_fact_check_evidence"
down_revision = "0013_ai_budget"
branch_labels = None
depends_on = None

_TABLE = "editorial_fact_check_reports"
_CHECK = "ck_editorial_fact_check_reports_evidence"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("evidence", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.create_check_constraint(_CHECK, _TABLE, "jsonb_typeof(evidence) = 'array'")
    op.execute(
        """
        WITH current_revisions AS (
            SELECT DISTINCT ON (draft_id, language) id, draft_id, language, original_revision_id
            FROM editorial_draft_revisions
            ORDER BY draft_id, language, number DESC
        )
        INSERT INTO jobs (
            id, kind, idempotency_key, payload, state,
            available_at, max_attempts, attempts, created_at, updated_at
        )
        SELECT gen_random_uuid(), 'editorial.fact_check', rev.id::text,
            jsonb_build_object('schema_version', 1, 'draft_id', draft.id,
                'revision_id', rev.id, 'language', rev.language),
            'queued', CURRENT_TIMESTAMP, 3, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        FROM current_revisions AS rev
        JOIN editorial_drafts AS draft ON draft.id = rev.draft_id
        JOIN current_revisions AS original ON original.draft_id = draft.id
            AND original.language = draft.language
        WHERE draft.kind IN ('own', 'external')
            AND (rev.id = original.id OR rev.original_revision_id = original.id)
            AND (draft.kind = 'own' OR draft.published_at IS NULL
                OR draft.published_at > CURRENT_TIMESTAMP - interval '336 hours')
            AND NOT EXISTS (
                SELECT 1 FROM editorial_fact_check_reports AS report
                WHERE report.draft_id = draft.id AND report.revision_id = rev.id
            )
        ON CONFLICT ON CONSTRAINT uq_jobs_kind_idempotency DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_fact_check_reports IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM editorial_fact_check_reports WHERE evidence <> '[]'::jsonb
            ) THEN
                RAISE EXCEPTION 'Сохранены снимки доказательств проверки фактов';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.drop_column(_TABLE, "evidence")
