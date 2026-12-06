"""Хранит признаки заполненных полей и зашифрованные настройки языкового доступа."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0045_platform_token_settings"
down_revision = "0044_platform_access_mode"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("publication_platforms", sa.Column("shared_credential_fields", ARRAY(sa.Text())))
    op.add_column("publication_account_bindings", sa.Column("credential_fields", ARRAY(sa.Text())))
    op.add_column("publication_account_bindings", sa.Column("setup_credential_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_publication_binding_setup_credential",
        "publication_account_bindings",
        "credentials",
        ["setup_credential_id"],
        ["id"],
    )
    op.execute(
        """
        UPDATE publication_platforms AS platform
        SET credential_mode = 'separate'
        WHERE platform.credential_mode = 'shared'
          AND platform.shared_credential_id IS NULL
          AND platform.credential_generation = 1
          AND EXISTS (
            SELECT 1
            FROM publication_destinations AS destination
            JOIN LATERAL (
                SELECT * FROM publication_control_routes
                WHERE destination_id = destination.id
                ORDER BY version DESC
                LIMIT 1
            ) AS route ON route.platform_version = platform.version
                       AND route.destination_url = destination.url
                       AND route.language = destination.language
                       AND (platform.adapter_key IS NULL
                            OR platform.adapter_key = route.adapter_key)
            JOIN credentials AS secret ON CAST(secret.id AS text) = route.credential_ref
                                      AND secret.provider = route.adapter_key
                                      AND secret.operation = 'publish'
            WHERE destination.platform_id = platform.id
              AND secret.revoked_at IS NULL
              AND (secret.expires_at IS NULL OR secret.expires_at > now())
          )
        """
    )


def downgrade() -> None:
    op.drop_constraint("fk_publication_binding_setup_credential", "publication_account_bindings")
    op.drop_column("publication_account_bindings", "setup_credential_id")
    op.drop_column("publication_account_bindings", "credential_fields")
    op.drop_column("publication_platforms", "shared_credential_fields")
