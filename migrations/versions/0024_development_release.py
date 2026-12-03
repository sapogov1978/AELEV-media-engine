"""Хранит первый выпуск новости разработки для хронологии и суточной квоты."""

import sqlalchemy as sa
from alembic import op

revision = "0024_development_release"
down_revision = "0023_external_release_quota"
branch_labels = None
depends_on = None

_RELEASES = "publication_development_releases"
_STARTED_INDEX = "ix_publication_development_releases_started_at"


def upgrade() -> None:
    op.create_table(
        _RELEASES,
        sa.Column(
            "source_revision_id", sa.Uuid(), sa.ForeignKey("source_revisions.id"), primary_key=True
        ),
        sa.Column(
            "draft_id", sa.Uuid(), sa.ForeignKey("publication_schedules.draft_id"), nullable=False
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("draft_id", name="uq_development_release_draft"),
    )
    op.create_index(_STARTED_INDEX, _RELEASES, ["started_at"])


def downgrade() -> None:
    op.execute("LOCK TABLE publication_development_releases IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM publication_development_releases) THEN
                RAISE EXCEPTION 'Нельзя удалить записи выпуска новостей разработки';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(_RELEASES)
