"""Разные типы браузерных сессий и Bearer-токенов."""

import sqlalchemy as sa
from alembic import op

revision = "0006_bearer_sessions"
down_revision = "0005_source_polling"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "web_sessions",
        sa.Column("kind", sa.String(7), nullable=False, server_default="browser"),
    )
    op.alter_column("web_sessions", "csrf_digest", existing_type=sa.LargeBinary(), nullable=True)
    op.create_check_constraint(
        "ck_web_sessions_kind",
        "web_sessions",
        "(kind = 'browser' AND csrf_digest IS NOT NULL) "
        "OR (kind = 'bearer' AND csrf_digest IS NULL)",
    )


def downgrade() -> None:
    op.execute("DELETE FROM web_sessions WHERE kind = 'bearer'")
    op.drop_constraint("ck_web_sessions_kind", "web_sessions", type_="check")
    op.alter_column("web_sessions", "csrf_digest", existing_type=sa.LargeBinary(), nullable=False)
    op.drop_column("web_sessions", "kind")
