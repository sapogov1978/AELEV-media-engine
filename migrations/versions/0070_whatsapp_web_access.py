"""Снятие доступа прежнего адаптера WhatsApp с сохранением адресов и истории."""

from alembic import op

revision = "0070_whatsapp_web_access"
down_revision = "0069_development_channels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        WITH old_bindings AS (
            SELECT credential_id, setup_credential_id
            FROM publication_account_bindings
            WHERE adapter_key = 'whatsapp' AND options ? 'newsletter_id'
        ), old_credentials AS (
            SELECT credential_id AS id FROM old_bindings
            UNION SELECT setup_credential_id FROM old_bindings
            UNION SELECT shared_credential_id FROM publication_platforms
                  WHERE adapter_key = 'whatsapp' AND 'token' = ANY(shared_credential_fields)
        )
        UPDATE credentials
        SET revoked_at = now(), updated_at = now(), nonce = NULL, ciphertext = NULL
        WHERE provider = 'whatsapp' AND revoked_at IS NULL
            AND id IN (SELECT id FROM old_credentials)
    """)
    # A new control post must qualify the browser session. Keep all existing delivery evidence.
    op.execute("""
        UPDATE publication_platforms AS p
        SET shared_credential_id = NULL, shared_credential_fields = NULL,
            credential_generation = credential_generation + 1,
            version = version + 1, access_only_updates = access_only_updates + 1
        WHERE p.adapter_key = 'whatsapp' AND (
            'token' = ANY(p.shared_credential_fields) OR EXISTS (
                SELECT 1 FROM publication_destinations AS d
                JOIN publication_account_bindings AS b ON b.destination_id = d.id
                WHERE d.platform_id = p.id AND b.adapter_key = 'whatsapp'
                    AND b.options ? 'newsletter_id'
                    AND b.credential_generation = p.credential_generation
            ) OR EXISTS (
                SELECT 1 FROM publication_destinations AS d
                JOIN publication_control_routes AS r ON r.destination_id = d.id
                WHERE d.platform_id = p.id AND r.adapter_key = 'whatsapp'
                    AND r.platform_version = p.version
            )
        )
    """)


def downgrade() -> None:
    # The old application cannot read a browser session. Revoked secrets cannot be restored.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM publication_account_bindings
                       WHERE adapter_key = 'whatsapp' AND options ? 'channel_id') THEN
                RAISE EXCEPTION 'Для отката привязок WhatsApp Web восстановите резервную копию.';
            END IF;
        END $$;
    """)
