"""Хранит версии маршрутов и контрольные согласования."""

import sqlalchemy as sa
from alembic import op

revision = "0025_control_routes"
down_revision = "0024_development_release"
branch_labels = None
depends_on = None

_ROUTES = "publication_control_routes"
_APPROVALS = "publication_control_approvals"
_ATTEMPTS = "publication_control_attempts"


def upgrade() -> None:
    op.create_table(
        _ROUTES,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "destination_id",
            sa.Uuid(),
            sa.ForeignKey("publication_destinations.id"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("platform_version", sa.Integer(), nullable=False),
        sa.Column("destination_url", sa.String(2048), nullable=False),
        sa.Column("language", sa.String(8), nullable=False),
        sa.Column("adapter_key", sa.String(64), nullable=False),
        sa.Column("credential_ref", sa.String(128), nullable=False),
        sa.Column("proposed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("qualified_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint(
            "destination_id", "version", name="uq_control_route_destination_version"
        ),
        sa.CheckConstraint(
            "version > 0 AND platform_version > 0", name="ck_control_route_versions"
        ),
        sa.CheckConstraint("language IN ('ru', 'sr-Latn', 'en')", name="ck_control_route_language"),
    )
    op.create_table(
        _APPROVALS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "route_id", sa.Uuid(), sa.ForeignKey(f"{_ROUTES}.id"), unique=True, nullable=False
        ),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("title", sa.String(300)),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("content_digest", sa.String(64), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        _ATTEMPTS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "approval_id", sa.Uuid(), sa.ForeignKey(f"{_APPROVALS}.id"), unique=True, nullable=False
        ),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("provider_reference", sa.String(512)),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "state IN ('reserved', 'accepted', 'unknown', 'published', 'absent')",
            name="ck_control_attempt_state",
        ),
        sa.CheckConstraint(
            "state <> 'published' OR provider_reference IS NOT NULL",
            name="ck_control_attempt_published_reference",
        ),
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE publication_control_routes, publication_control_approvals, "
        "publication_control_attempts IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_control_routes) THEN
                RAISE EXCEPTION 'Нельзя удалить сохранённые маршруты контрольного выпуска';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(_ATTEMPTS)
    op.drop_table(_APPROVALS)
    op.drop_table(_ROUTES)
