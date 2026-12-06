"""Хранит режим доступа площадки и ссылку на общий секрет."""

import sqlalchemy as sa
from alembic import op

revision = "0044_platform_access_mode"
down_revision = "0043_actor_telegram_username"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "publication_platforms",
        sa.Column("credential_mode", sa.String(8), nullable=False, server_default="shared"),
    )
    op.add_column(
        "publication_platforms",
        sa.Column("credential_generation", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column("publication_platforms", sa.Column("shared_credential_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_publication_platform_shared_credential",
        "publication_platforms",
        "credentials",
        ["shared_credential_id"],
        ["id"],
    )
    op.create_check_constraint(
        "ck_publication_platform_access_mode",
        "publication_platforms",
        "credential_mode IN ('shared', 'separate')",
    )
    op.add_column(
        "publication_account_bindings",
        sa.Column("credential_generation", sa.Integer(), nullable=False, server_default="1"),
    )
    op.execute(
        """
        UPDATE publication_platforms AS platform
        SET credential_mode = 'separate'
        WHERE EXISTS (
            SELECT 1
            FROM publication_destinations AS destination
            JOIN publication_account_bindings AS binding ON binding.destination_id = destination.id
            WHERE destination.platform_id = platform.id
        )
        """
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE publication_platforms, publication_account_bindings IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM publication_platforms
                WHERE shared_credential_id IS NOT NULL OR credential_generation > 1
            ) THEN
                RAISE EXCEPTION 'Предыдущая схема не поддерживает сохранённый режим доступа';
            END IF;
        END
        $$;
        """
    )
    op.drop_column("publication_account_bindings", "credential_generation")
    op.drop_constraint("ck_publication_platform_access_mode", "publication_platforms")
    op.drop_constraint("fk_publication_platform_shared_credential", "publication_platforms")
    op.drop_column("publication_platforms", "shared_credential_id")
    op.drop_column("publication_platforms", "credential_generation")
    op.drop_column("publication_platforms", "credential_mode")
