"""Хранит языки редакции и сохраняет набор языков черновиков."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0054_editorial_languages"
down_revision = "0053_editorial_operator_roles"
branch_labels = None
depends_on = None

_SIZE = 63
_LEGACY = "'{ru,sr-Latn,en}'"
_COLUMNS = (
    ("editorial_drafts", "language", "ck_editorial_drafts_language", 8),
    ("editorial_drafts", "material_language", "ck_editorial_drafts_material_language", 2),
    ("editorial_draft_revisions", "language", "ck_editorial_draft_revisions_language", 8),
    ("publication_destinations", "language", "ck_publication_destination_language", 8),
    ("publication_control_routes", "language", "ck_control_route_language", 8),
    ("analytics_publications", "language", "ck_analytics_publication_language", 8),
    ("editorial_development_proposals", "language", None, 8),
)


def upgrade() -> None:
    for table, column, constraint, old_size in _COLUMNS:
        if constraint:
            op.drop_constraint(constraint, table, type_="check")
        op.alter_column(table, column, existing_type=sa.String(old_size), type_=sa.String(_SIZE))
    op.alter_column(
        "editorial_drafts",
        "release_languages",
        existing_type=ARRAY(sa.String(8)),
        type_=ARRAY(sa.String(_SIZE)),
    )
    for table in ("editorial_drafts", "editorial_development_proposals"):
        op.add_column(
            table,
            sa.Column(
                "working_languages",
                ARRAY(sa.String(_SIZE)),
                nullable=False,
                server_default=sa.text(_LEGACY),
            ),
        )
    op.create_table(
        "editorial_language_settings",
        sa.Column("id", sa.Boolean(), primary_key=True),
        sa.Column("languages", ARRAY(sa.String(_SIZE)), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.CheckConstraint("id", name="ck_editorial_language_settings_singleton"),
        sa.CheckConstraint("cardinality(languages) > 0", name="ck_editorial_languages_nonempty"),
        sa.CheckConstraint("version > 0", name="ck_editorial_language_settings_version"),
    )
    op.execute("""
        INSERT INTO editorial_language_settings (id, version, languages)
        SELECT true, 1,
            CASE WHEN EXISTS (SELECT 1 FROM actors) OR EXISTS (SELECT 1 FROM publication_platforms)
                 THEN '{ru,sr-Latn,en}'::varchar[] ELSE '{ru}'::varchar[] END
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM editorial_drafts WHERE working_languages <> '{ru,sr-Latn,en}')
               OR EXISTS (SELECT 1 FROM editorial_language_settings WHERE version > 1) THEN
                RAISE EXCEPTION 'Откат потеряет выбранные языки редакции';
            END IF;
        END $$;
    """)
    op.drop_table("editorial_language_settings")
    for table in ("editorial_drafts", "editorial_development_proposals"):
        op.drop_column(table, "working_languages")
    op.alter_column(
        "editorial_drafts",
        "release_languages",
        existing_type=ARRAY(sa.String(_SIZE)),
        type_=ARRAY(sa.String(8)),
    )
    for table, column, constraint, old_size in _COLUMNS:
        if constraint:
            legacy = (
                "('en', 'ru', 'sr')" if column == "material_language" else "('ru', 'sr-Latn', 'en')"
            )
            op.create_check_constraint(constraint, table, f"{column} IN {legacy}")
        op.alter_column(table, column, existing_type=sa.String(_SIZE), type_=sa.String(old_size))
