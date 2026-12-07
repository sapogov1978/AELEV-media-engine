"""Заменяет роль автора и хранит передачу черновика редактору."""

import sqlalchemy as sa
from alembic import op

revision = "0053_editorial_operator_roles"
down_revision = "0052_explicit_original_approval"
branch_labels = None
depends_on = None

_ROLES_CHECK = "ck_actor_roles_role"


def upgrade() -> None:
    op.drop_constraint(_ROLES_CHECK, "actor_roles", type_="check")
    op.execute("UPDATE actor_roles SET role = 'operator' WHERE role = 'author'")
    op.create_check_constraint(
        _ROLES_CHECK, "actor_roles", "role IN ('operator', 'editor', 'administrator')"
    )
    op.add_column("editorial_drafts", sa.Column("editor_requested_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("editorial_drafts", "editor_requested_at")
    op.drop_constraint(_ROLES_CHECK, "actor_roles", type_="check")
    op.execute("UPDATE actor_roles SET role = 'author' WHERE role = 'operator'")
    op.create_check_constraint(
        _ROLES_CHECK, "actor_roles", "role IN ('author', 'editor', 'administrator')"
    )
