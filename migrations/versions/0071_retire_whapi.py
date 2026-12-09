"""Освободить сохранённые площадки для будущего адаптера WhatsApp."""

from alembic import op

revision = "0071_retire_whapi"
down_revision = "0070_whatsapp_web_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE publication_platforms
        SET adapter_key = NULL, version = version + 1
        WHERE adapter_key = 'whatsapp'
    """)


def downgrade() -> None:
    # Предыдущая версия заново подбирает установленный адаптер по адресу назначения.
    pass
