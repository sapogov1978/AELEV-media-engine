"""Хранит связи учётных данных с аккаунтами площадок."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0033_publication_accounts"
down_revision = "0032_adapter_event_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("publication_platforms", sa.Column("adapter_key", sa.String(64)))
    op.create_table(
        "publication_account_bindings",
        sa.Column("credential_id", sa.Uuid(), sa.ForeignKey("credentials.id"), primary_key=True),
        sa.Column(
            "destination_id",
            sa.Uuid(),
            sa.ForeignKey("publication_destinations.id"),
            nullable=False,
        ),
        sa.Column("adapter_key", sa.String(64), nullable=False),
        sa.Column("destination_url", sa.String(2048), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("options", JSONB(), nullable=False),
        sa.CheckConstraint("version > 0", name="ck_publication_account_binding_version"),
        sa.CheckConstraint(
            "jsonb_typeof(options) = 'object'", name="ck_publication_account_binding_options"
        ),
        sa.UniqueConstraint(
            "destination_id", "version", name="uq_publication_account_binding_version"
        ),
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE publication_platforms, publication_account_bindings IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_account_bindings)
            OR EXISTS (SELECT 1 FROM publication_platforms WHERE adapter_key IS NOT NULL)
            THEN
                RAISE EXCEPTION 'Предыдущая схема не поддерживает настройки адаптеров площадок';
            END IF;
        END
        $$;
        """
    )
    op.drop_table("publication_account_bindings")
    op.drop_column("publication_platforms", "adapter_key")
