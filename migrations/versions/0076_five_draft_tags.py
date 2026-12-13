"""Разрешить выбор четырёх или пяти хештегов для поста."""

from alembic import op

revision = "0076_five_draft_tags"
down_revision = "0075_control_route_versions"
branch_labels = None
depends_on = None

_CHECK = "ck_editorial_drafts_tag_count"
_TABLE = "editorial_drafts"


def upgrade() -> None:
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.create_check_constraint(_CHECK, _TABLE, "jsonb_array_length(tags) IN (0, 2, 3, 4, 5)")


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM editorial_drafts WHERE jsonb_array_length(tags) > 3) THEN
                RAISE EXCEPTION 'Нельзя откатить схему, пока в черновиках больше трёх хештегов';
            END IF;
        END $$;
    """)
    op.drop_constraint(_CHECK, _TABLE, type_="check")
    op.create_check_constraint(_CHECK, _TABLE, "jsonb_array_length(tags) IN (0, 2, 3)")
