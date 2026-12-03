"""Хранит суточную квоту и начало выпуска внешнего материала."""

import sqlalchemy as sa
from alembic import op

revision = "0023_external_release_quota"
down_revision = "0022_manual_publication"
branch_labels = None
depends_on = None

_CONTROL = "publication_delivery_control"
_SCHEDULES = "publication_schedules"
_RELEASES = "publication_external_releases"
_LIMIT_CHECK = "ck_publication_external_daily_limit"


def upgrade() -> None:
    op.add_column(
        _CONTROL,
        sa.Column("external_daily_limit", sa.Integer(), nullable=False, server_default="2"),
    )
    op.add_column(
        _CONTROL,
        sa.Column(
            "editorial_timezone", sa.String(128), nullable=False, server_default="Europe/Belgrade"
        ),
    )
    op.create_check_constraint(_LIMIT_CHECK, _CONTROL, "external_daily_limit IN (2, 3)")
    op.alter_column(_CONTROL, "external_daily_limit", server_default=None)
    op.alter_column(_CONTROL, "editorial_timezone", server_default=None)
    op.alter_column(
        _SCHEDULES, "scheduled_at", existing_type=sa.DateTime(timezone=True), nullable=True
    )
    op.create_table(
        _RELEASES,
        sa.Column("draft_id", sa.Uuid(), sa.ForeignKey(f"{_SCHEDULES}.draft_id"), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_publication_external_releases_started_at", _RELEASES, ["started_at"])


def downgrade() -> None:
    op.execute(
        "LOCK TABLE publication_delivery_control, publication_schedules, "
        "publication_external_releases IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_external_releases)
                OR EXISTS (SELECT 1 FROM publication_schedules WHERE scheduled_at IS NULL)
                OR EXISTS (
                    SELECT 1 FROM publication_delivery_control
                    WHERE external_daily_limit <> 2 OR editorial_timezone <> 'Europe/Belgrade'
                )
            THEN
                RAISE EXCEPTION 'Нельзя удалить действующие настройки или записи внешней очереди';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(_RELEASES)
    op.alter_column(
        _SCHEDULES, "scheduled_at", existing_type=sa.DateTime(timezone=True), nullable=False
    )
    op.drop_constraint(_LIMIT_CHECK, _CONTROL, type_="check")
    op.drop_column(_CONTROL, "editorial_timezone")
    op.drop_column(_CONTROL, "external_daily_limit")
