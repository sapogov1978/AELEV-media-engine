"""Отделяет решение редактора от тематического отбора внешней ревизии."""

import sqlalchemy as sa
from alembic import op

revision = "0020_external_candidate_decision"
down_revision = "0019_editorial_selection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "editorial_candidate_decisions",
        sa.Column("revision_id", sa.Uuid(), primary_key=True),
        sa.Column("policy_version", sa.Integer(), primary_key=True),
        sa.Column("decision", sa.String(8), nullable=False),
        sa.Column("editor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ("revision_id", "policy_version"),
            ("editorial_selections.revision_id", "editorial_selections.policy_version"),
            name="fk_candidate_decision_selection",
        ),
        sa.CheckConstraint(
            "decision IN ('accepted', 'rejected')", name="ck_candidate_decision_value"
        ),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_candidate_decisions IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM editorial_candidate_decisions) THEN
                RAISE EXCEPTION 'Нельзя убрать сохранённые решения по внешним материалам';
            END IF;
        END
        $$;
        """
    )
    op.drop_table("editorial_candidate_decisions")
