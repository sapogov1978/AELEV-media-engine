"""Создание долговечной очереди задач и журнала попыток."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(80), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "queued",
                "running",
                "succeeded",
                "dead_letter",
                native_enum=False,
                create_constraint=True,
                name="ck_jobs_state",
            ),
            nullable=False,
        ),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("lease_token", sa.Uuid()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("kind", "idempotency_key", name="uq_jobs_kind_idempotency"),
        sa.CheckConstraint("length(kind) > 0", name="ck_jobs_kind_present"),
        sa.CheckConstraint("length(idempotency_key) > 0", name="ck_jobs_key_present"),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_jobs_payload_object"),
        sa.CheckConstraint(
            "max_attempts >= 1 AND attempts >= 0 AND attempts <= max_attempts",
            name="ck_jobs_attempts",
        ),
        sa.CheckConstraint(
            "(state = 'running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (state <> 'running' AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_jobs_lease_state",
        ),
    )
    op.create_index(
        "ix_jobs_queued",
        "jobs",
        ["available_at", "id"],
        postgresql_where=sa.text("state = 'queued'"),
    )
    op.create_index(
        "ix_jobs_running",
        "jobs",
        ["lease_expires_at", "id"],
        postgresql_where=sa.text("state = 'running'"),
    )
    op.create_table(
        "job_attempts",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("lease_token", sa.Uuid(), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "running",
                "succeeded",
                "retry",
                "dead_letter",
                "expired",
                native_enum=False,
                create_constraint=True,
                name="ck_job_attempts_state",
            ),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(32)),
        sa.PrimaryKeyConstraint("job_id", "number"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"]),
        sa.UniqueConstraint("lease_token", name="uq_job_attempts_lease_token"),
        sa.CheckConstraint("number >= 1", name="ck_job_attempts_number"),
        sa.CheckConstraint(
            "(state = 'running' AND finished_at IS NULL) "
            "OR (state <> 'running' AND finished_at IS NOT NULL)",
            name="ck_job_attempts_finished_state",
        ),
    )


def downgrade() -> None:
    op.drop_table("job_attempts")
    op.drop_index("ix_jobs_running", table_name="jobs")
    op.drop_index("ix_jobs_queued", table_name="jobs")
    op.drop_table("jobs")
