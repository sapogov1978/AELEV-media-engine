"""Хранит точные назначения, попытки и сверку автоматических отправок."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0027_automatic_delivery"
down_revision = "0026_manual_release_retry"
branch_labels = None
depends_on = None

_INTENTS = "publication_automatic_intents"
_ATTEMPTS = "publication_automatic_attempts"
_OBSERVATIONS = "publication_automatic_observations"


def upgrade() -> None:
    op.create_table(
        _INTENTS,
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
        sa.Column(
            "route_id", sa.Uuid(), sa.ForeignKey("publication_control_routes.id"), nullable=False
        ),
        sa.Column("destination_url", sa.String(2048), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True)),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("approval_id", "destination_id", name="uq_automatic_intent_target"),
    )
    op.create_table(
        _ATTEMPTS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "intent_id",
            sa.Uuid(),
            sa.ForeignKey(f"{_INTENTS}.id"),
            unique=True,
            nullable=False,
        ),
        sa.Column(
            "draft_id", sa.Uuid(), sa.ForeignKey("publication_schedules.draft_id"), nullable=False
        ),
        sa.Column(
            "destination_id",
            sa.Uuid(),
            sa.ForeignKey("publication_destinations.id"),
            nullable=False,
        ),
        sa.Column("destination_url", sa.String(2048), nullable=False),
        sa.Column("destination_url_digest", sa.LargeBinary(32), nullable=False),
        sa.Column("adapter_key", sa.String(64), nullable=False),
        sa.Column("request_snapshot", JSONB, nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("provider_reference", sa.String(512)),
        sa.Column("send_number", sa.Integer(), nullable=False),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("send_number > 0", name="ck_automatic_attempt_send_number"),
        sa.CheckConstraint(
            "state IN ('reserved', 'accepted', 'unknown', 'published', 'absent')",
            name="ck_automatic_attempt_state",
        ),
        sa.CheckConstraint(
            "state <> 'published' OR provider_reference IS NOT NULL",
            name="ck_automatic_attempt_published_reference",
        ),
    )
    op.create_index(
        "uq_automatic_attempt_occupied_account",
        _ATTEMPTS,
        ["draft_id", "destination_id", "destination_url_digest"],
        unique=True,
        postgresql_where=sa.text("state IN ('reserved', 'accepted', 'unknown', 'published')"),
    )
    op.create_index(
        "uq_automatic_attempt_published_reference",
        _ATTEMPTS,
        ["destination_id", "destination_url_digest", "provider_reference"],
        unique=True,
        postgresql_where=sa.text("state = 'published'"),
    )
    op.create_table(
        _OBSERVATIONS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("attempt_id", sa.Uuid(), sa.ForeignKey(f"{_ATTEMPTS}.id"), nullable=False),
        sa.Column("send_number", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("provider_reference", sa.String(512)),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("send_number > 0", name="ck_automatic_observation_send_number"),
        sa.CheckConstraint(
            "state IN ('accepted', 'unknown', 'published', 'absent')",
            name="ck_automatic_observation_state",
        ),
        sa.CheckConstraint(
            "state <> 'published' OR provider_reference IS NOT NULL",
            name="ck_automatic_observation_published_reference",
        ),
    )
    op.create_index(
        "ix_automatic_observation_history", _OBSERVATIONS, ["attempt_id", "observed_at"]
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE publication_automatic_intents, publication_automatic_attempts, "
        "publication_automatic_observations IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_automatic_intents) THEN
                RAISE EXCEPTION 'Нельзя удалить сохранённые автоматические отправки';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(_OBSERVATIONS)
    op.drop_table(_ATTEMPTS)
    op.drop_table(_INTENTS)
