"""Реестр источников и долговечное происхождение материалов."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_source_registry"
down_revision = "0003_inbound_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sources",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("adapter", sa.String(40), nullable=False),
        sa.Column("external_id", sa.String(512), nullable=False),
        sa.Column("display_name", sa.String(300), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("access", sa.String(16), nullable=False),
        sa.Column("permissions", postgresql.ARRAY(sa.String(5)), nullable=False),
        sa.Column("credential_id", sa.Uuid(), sa.ForeignKey("credentials.id"), nullable=True),
        sa.Column("poll_interval_seconds", sa.Integer(), nullable=True),
        sa.Column("cursor", sa.String(2048), nullable=True),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("observation_number", sa.BigInteger(), nullable=False),
        sa.Column("last_read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("initial_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("adapter", "external_id", name="uq_sources_adapter_external"),
        sa.CheckConstraint("kind IN ('development', 'external')", name="ck_sources_kind"),
        sa.CheckConstraint(
            "status IN ('candidate', 'active', 'paused', 'archived')", name="ck_sources_status"
        ),
        sa.CheckConstraint(
            "access IN ('unverified', 'public', 'authorized', 'revoked', 'editor_provided')",
            name="ck_sources_access",
        ),
        sa.CheckConstraint(
            "kind <> 'development' OR (adapter = 'github' AND access <> 'authorized')",
            name="ck_sources_development",
        ),
        sa.CheckConstraint(
            "status <> 'active' OR access IN ('public', 'authorized') "
            "OR (adapter = 'manual' AND access = 'editor_provided')",
            name="ck_sources_active_access",
        ),
        sa.CheckConstraint(
            "policy_version > 0 AND observation_number >= 0", name="ck_sources_versions"
        ),
        sa.CheckConstraint(
            "poll_interval_seconds IS NULL OR poll_interval_seconds > 0",
            name="ck_sources_interval",
        ),
    )
    op.create_index("ix_sources_kind_status", "sources", ["kind", "status"])
    op.create_table(
        "source_history",
        sa.Column("source_id", sa.Uuid(), sa.ForeignKey("sources.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=True),
        sa.Column("credential_id", sa.Uuid(), sa.ForeignKey("credentials.id"), nullable=True),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settings", postgresql.JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("source_id", "version"),
        sa.CheckConstraint("version > 0", name="ck_source_history_version"),
    )
    op.create_table(
        "source_revisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("source_name", sa.String(300), nullable=False),
        sa.Column("source_external_id", sa.String(512), nullable=False),
        sa.Column("external_id", sa.String(512), nullable=False),
        sa.Column("revision", sa.String(512), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("prepared_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("observation_number", sa.BigInteger(), nullable=False),
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.Column("title", sa.String(300), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("jobs.id"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["source_id", "source_version"],
            ["source_history.source_id", "source_history.version"],
            name="fk_source_revisions_policy",
        ),
        sa.UniqueConstraint(
            "source_id", "external_id", "revision", name="uq_source_revisions_external_revision"
        ),
        sa.UniqueConstraint("job_id", name="uq_source_revisions_job"),
        sa.CheckConstraint("observation_number > 0", name="ck_source_revisions_observation"),
    )
    op.create_index(
        "ix_source_revisions_observation",
        "source_revisions",
        ["source_id", "external_id", "observation_number"],
    )


def downgrade() -> None:
    op.drop_table("source_revisions")
    op.drop_table("source_history")
    op.drop_table("sources")
