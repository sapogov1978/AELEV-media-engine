"""Добавляет реестр хештегов и выбор хештегов черновика."""

from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0031_publication_tags"
down_revision = "0030_optional_destination_url"
branch_labels = None
depends_on = None

_NAMES = (
    "#MarketIntelligence",
    "#ComplexSystems",
    "#DecisionMaking",
    "#DataDiscovery",
    "#SignalDetection",
    "#KnowlegeGraph",
    "#SystemArchitecture",
    "#Engineering",
    "#ProductDevelopment",
    "#Infrastucture",
    "#AI",
    "#ML",
    "#Research",
    "#FinansialMarkets",
    "#MarketDynamics",
    "#Economics",
    "#Experimentation",
    "#Validation",
    "#SystemsThinking",
)
_CHECK = "ck_editorial_drafts_tag_count"


def upgrade() -> None:
    tags = op.create_table(
        "editorial_tags",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(65), nullable=False),
        sa.Column("name_key", sa.String(192), nullable=False),
        sa.UniqueConstraint("name_key", name="uq_editorial_tags_name_key"),
    )
    op.bulk_insert(
        tags,
        [
            {
                "id": uuid5(NAMESPACE_URL, f"aelev-media-engine:tag:{name}"),
                "name": name,
                "name_key": name.casefold(),
            }
            for name in _NAMES
        ],
    )
    op.add_column(
        "editorial_drafts",
        sa.Column("tags", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.create_check_constraint(_CHECK, "editorial_drafts", "jsonb_array_length(tags) IN (0, 2, 3)")


def downgrade() -> None:
    op.execute("LOCK TABLE editorial_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM editorial_drafts WHERE tags <> '[]'::jsonb) THEN
                RAISE EXCEPTION 'Нельзя откатить схему с хештегами в черновиках';
            END IF;
        END
        $$;
        """
    )
    op.drop_constraint(_CHECK, "editorial_drafts", type_="check")
    op.drop_column("editorial_drafts", "tags")
    op.drop_table("editorial_tags")
