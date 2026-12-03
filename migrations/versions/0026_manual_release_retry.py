"""Хранит подтверждённое отсутствие поста и связь попыток ручного выпуска."""

import sqlalchemy as sa
from alembic import op

revision = "0026_manual_release_retry"
down_revision = "0025_control_routes"
branch_labels = None
depends_on = None

_ATTEMPTS = "publication_manual_attempts"
_STATE = "ck_manual_attempt_state"
_RETRY_CHECK = "ck_manual_attempt_retry_from"
_RETRY_FK = "fk_manual_attempt_retry_from"
_RETRY_UNIQUE = "uq_manual_attempt_retry_from"
_PREVIOUS_UNIQUE = "uq_manual_attempt_approval_destination"
_CURRENT_UNIQUE = "uq_manual_attempt_current_approval_destination"


def upgrade() -> None:
    op.add_column(_ATTEMPTS, sa.Column("retry_from_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(_RETRY_FK, _ATTEMPTS, _ATTEMPTS, ["retry_from_id"], ["id"])
    op.create_unique_constraint(_RETRY_UNIQUE, _ATTEMPTS, ["retry_from_id"])
    op.create_check_constraint(
        _RETRY_CHECK,
        _ATTEMPTS,
        "retry_from_id IS NULL OR (retry_from_id <> id AND started_at IS NOT NULL)",
    )
    op.drop_constraint(_STATE, _ATTEMPTS, type_="check")
    op.create_check_constraint(
        _STATE, _ATTEMPTS, "state IN ('started', 'published', 'cancelled', 'absent')"
    )
    # В прежней схеме подтверждённое отсутствие сохранялось как отмена начатой попытки.
    op.execute(
        """
        UPDATE publication_manual_attempts AS attempt
        SET state = 'absent'
        WHERE attempt.state = 'cancelled' AND attempt.started_at IS NOT NULL
          AND EXISTS (
            SELECT 1 FROM security_audit AS audit
            WHERE audit.subject_id = attempt.id
              AND audit.action = 'publication.manual_absence_confirmed'
              AND audit.actor_id IS NOT NULL
          )
        """
    )
    op.drop_constraint(_PREVIOUS_UNIQUE, _ATTEMPTS, type_="unique")
    op.create_index(
        _CURRENT_UNIQUE,
        _ATTEMPTS,
        ["approval_id", "destination_id"],
        unique=True,
        postgresql_where=sa.text("state <> 'absent'"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE publication_manual_attempts IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM publication_manual_attempts WHERE retry_from_id IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Нельзя удалить сохранённые связи повторных отправок';
            END IF;
        END
        $$;
        """
    )
    op.create_unique_constraint(_PREVIOUS_UNIQUE, _ATTEMPTS, ["approval_id", "destination_id"])
    op.drop_index(_CURRENT_UNIQUE, table_name=_ATTEMPTS)
    op.execute("UPDATE publication_manual_attempts SET state = 'cancelled' WHERE state = 'absent'")
    op.drop_constraint(_STATE, _ATTEMPTS, type_="check")
    op.create_check_constraint(_STATE, _ATTEMPTS, "state IN ('started', 'published', 'cancelled')")
    op.drop_constraint(_RETRY_CHECK, _ATTEMPTS, type_="check")
    op.drop_constraint(_RETRY_UNIQUE, _ATTEMPTS, type_="unique")
    op.drop_constraint(_RETRY_FK, _ATTEMPTS, type_="foreignkey")
    op.drop_column(_ATTEMPTS, "retry_from_id")
