"""Сохраняет расписание и попытки ручного выпуска собственных постов."""

import sqlalchemy as sa
from alembic import op

revision = "0022_manual_publication"
down_revision = "0021_publication_pause"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "publication_schedules",
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey("editorial_drafts.id"), primary_key=True),
        sa.Column(
            "approval_id", sa.Uuid(), sa.ForeignKey("publication_approvals.id"), nullable=False
        ),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "publication_manual_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "draft_id", sa.Uuid(), sa.ForeignKey("publication_schedules.draft_id"), nullable=False
        ),
        sa.Column(
            "approval_id", sa.Uuid(), sa.ForeignKey("publication_approvals.id"), nullable=False
        ),
        sa.Column(
            "destination_id",
            sa.Uuid(),
            sa.ForeignKey("publication_destinations.id"),
            nullable=False,
        ),
        sa.Column("destination_url", sa.String(2048), nullable=False),
        sa.Column("destination_url_digest", sa.LargeBinary(32), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("started_by", sa.Uuid(), sa.ForeignKey("actors.id")),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("publication_url", sa.String(2048)),
        sa.UniqueConstraint(
            "approval_id", "destination_id", name="uq_manual_attempt_approval_destination"
        ),
        sa.CheckConstraint(
            "state IN ('started', 'published', 'cancelled')", name="ck_manual_attempt_state"
        ),
        sa.CheckConstraint(
            "(state = 'published') = (publication_url IS NOT NULL)", name="ck_manual_attempt_url"
        ),
        sa.CheckConstraint(
            "(started_at IS NULL) = (started_by IS NULL) AND "
            "(state = 'cancelled' OR started_at IS NOT NULL)",
            name="ck_manual_attempt_start",
        ),
    )
    op.create_index(
        "uq_manual_attempt_active_destination",
        "publication_manual_attempts",
        ["draft_id", "destination_id", "destination_url_digest"],
        unique=True,
        postgresql_where=sa.text("state IN ('started', 'published')"),
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE publication_schedules, publication_manual_attempts IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_schedules) THEN
                RAISE EXCEPTION 'Нельзя удалить сохранённое расписание и результаты выпуска';
            END IF;
        END
        $$;
        """
    )
    op.drop_table("publication_manual_attempts")
    op.drop_table("publication_schedules")
