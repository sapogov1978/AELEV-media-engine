"""Сохранить решение редактора о записи ченджлога."""

import sqlalchemy as sa
from alembic import op

revision = "0074_development_editor"
down_revision = "0073_platform_credential_edits"
branch_labels = None
depends_on = None

_TABLE = "editorial_development_proposals"
_OLD = "'draft_created', 'technical_only', 'unconfirmed_impact', 'unavailable', 'already_prepared'"


def _decisions(values: str) -> None:
    name = "ck_development_proposals_decision"
    op.drop_constraint(name, _TABLE, type_="check")
    op.create_check_constraint(name, _TABLE, f"decision IN ({values})")


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("editor_action", sa.String(7)))
    op.add_column(_TABLE, sa.Column("editor_reason", sa.String(600)))
    op.add_column(
        _TABLE, sa.Column("merge_draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"))
    )
    op.add_column(_TABLE, sa.Column("quote_start", sa.Integer()))
    op.add_column(_TABLE, sa.Column("quote_length", sa.Integer()))
    _decisions(_OLD + ", 'merge', 'digest', 'skip'")
    op.create_check_constraint(
        "ck_development_proposals_editor",
        _TABLE,
        "(editor_action IS NULL AND editor_reason IS NULL AND merge_draft_id IS NULL "
        "AND quote_start IS NULL AND quote_length IS NULL "
        "AND (decision IS NULL OR decision NOT IN ('merge', 'digest', 'skip'))) OR "
        "(editor_action IS NOT NULL AND editor_reason IS NOT NULL AND "
        "((editor_action = 'PUBLISH' AND merge_draft_id IS NULL AND "
        "quote_start IS NOT NULL AND quote_start >= 0 AND quote_length IS NOT NULL "
        "AND quote_length BETWEEN 12 AND 2000 AND "
        "(decision IS NULL OR decision NOT IN ('merge', 'digest', 'skip'))) OR "
        "(editor_action IN ('MERGE', 'DIGEST', 'SKIP') AND decision IS NOT NULL AND "
        "decision = lower(editor_action) AND quote_start IS NULL AND quote_length IS NULL "
        "AND (editor_action = 'MERGE') = (merge_draft_id IS NOT NULL))))",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_development_proposals IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM editorial_development_proposals WHERE editor_action IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Нельзя удалить решения редактора ченджлога';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint("ck_development_proposals_editor", _TABLE, type_="check")
    _decisions(_OLD)
    for column in (
        "quote_length",
        "quote_start",
        "merge_draft_id",
        "editor_reason",
        "editor_action",
    ):
        op.drop_column(_TABLE, column)
