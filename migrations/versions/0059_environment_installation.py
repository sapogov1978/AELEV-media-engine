"""Привязка настроек для установок из окружения."""

from alembic import op

revision = "0059_environment_installation"
down_revision = "0058_ai_cost_reporting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO installation_bindings (id, identity, version) "
        "VALUES (1, gen_random_uuid(), 1) ON CONFLICT (id) DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DELETE FROM installation_bindings WHERE configuration IS NULL AND version = 1")
