"""Сохраняет явный выбор автоматического маршрута для аккаунта публикации."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0028_automatic_route_selection"
down_revision = "0027_automatic_delivery"
branch_labels = None
depends_on = None

_SELECTION = "publication_selections"
_ROUTES_CHECK = "ck_publication_selection_automatic_routes"


def upgrade() -> None:
    op.add_column(
        _SELECTION,
        sa.Column(
            "automatic_routes", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
    )
    op.create_check_constraint(
        _ROUTES_CHECK, _SELECTION, "jsonb_typeof(automatic_routes) = 'object'"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE publication_selections, publication_approvals IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_selections WHERE automatic_routes <> '{}'::jsonb)
              OR EXISTS (
                SELECT 1 FROM publication_approvals
                WHERE targets @> '[{"mode":"automatic"}]'::jsonb
              )
            THEN
                RAISE EXCEPTION 'Нельзя убрать согласованный выбор автоматического маршрута';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(_ROUTES_CHECK, _SELECTION, type_="check")
    op.drop_column(_SELECTION, "automatic_routes")
