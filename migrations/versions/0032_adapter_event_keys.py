"""Разрешает ключи входящих событий от новых адаптеров."""

import sqlalchemy as sa
from alembic import op

revision = "0032_adapter_event_keys"
down_revision = "0031_publication_tags"
branch_labels = None
depends_on = None

_EVENTS = "inbound_events"
_PROVIDER = "ck_inbound_events_provider"
_SOURCE = "ck_sources_development"


def upgrade() -> None:
    op.drop_constraint(_PROVIDER, _EVENTS, type_="check")
    op.alter_column(
        _EVENTS,
        "provider",
        existing_type=sa.String(16),
        type_=sa.String(64),
        existing_nullable=False,
    )
    op.create_check_constraint(_PROVIDER, _EVENTS, "provider ~ '^[a-z][a-z0-9_.-]{0,63}$'")
    op.drop_constraint(_SOURCE, "sources", type_="check")
    op.create_check_constraint(
        _SOURCE, "sources", "kind <> 'development' OR access <> 'authorized'"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE inbound_events, sources IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM inbound_events WHERE provider NOT IN ('github', 'telegram', 'tick')
            ) OR EXISTS (
                SELECT 1 FROM sources WHERE kind = 'development' AND adapter <> 'github'
            )
            THEN
                RAISE EXCEPTION 'Предыдущая схема не поддерживает записи новых адаптеров';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(_PROVIDER, _EVENTS, type_="check")
    op.alter_column(
        _EVENTS,
        "provider",
        existing_type=sa.String(64),
        type_=sa.String(16),
        existing_nullable=False,
    )
    op.create_check_constraint(_PROVIDER, _EVENTS, "provider IN ('github', 'telegram', 'tick')")
    op.drop_constraint(_SOURCE, "sources", type_="check")
    op.create_check_constraint(
        _SOURCE,
        "sources",
        "kind <> 'development' OR (adapter = 'github' AND access <> 'authorized')",
    )
