"""Разрешает согласование поста до выбора назначений."""

from alembic import op

revision = "0035_approval_without_routes"
down_revision = "0034_material_languages"
branch_labels = None
depends_on = None

_TABLE = "publication_approvals"
_VERSIONS = "ck_publication_approval_versions"
_TARGETS = "ck_publication_approval_targets"


def upgrade() -> None:
    op.drop_constraint(_VERSIONS, _TABLE, type_="check")
    op.drop_constraint(_TARGETS, _TABLE, type_="check")
    op.create_check_constraint(_VERSIONS, _TABLE, "draft_version > 0 AND selection_version >= 0")
    op.create_check_constraint(_TARGETS, _TABLE, "jsonb_typeof(targets) = 'array'")


def downgrade() -> None:
    op.execute("LOCK TABLE publication_approvals IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM publication_approvals
                WHERE selection_version = 0 OR targets = '[]'::jsonb
            )
            THEN
                RAISE EXCEPTION 'Нельзя убрать согласования без назначений';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(_VERSIONS, _TABLE, type_="check")
    op.drop_constraint(_TARGETS, _TABLE, type_="check")
    op.create_check_constraint(_VERSIONS, _TABLE, "draft_version > 0 AND selection_version > 0")
    op.create_check_constraint(
        _TARGETS, _TABLE, "jsonb_typeof(targets) = 'array' AND targets <> '[]'::jsonb"
    )
