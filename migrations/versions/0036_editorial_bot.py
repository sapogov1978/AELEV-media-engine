"""Хранит приглашения редакторов и сведения о пересылках."""

import sqlalchemy as sa
from alembic import op

from aelev_media_engine.editorial_bot import models as editorial_bot_models  # noqa: F401

revision = "0036_editorial_bot"
down_revision = "0035_approval_without_routes"
branch_labels = None
depends_on = None

_INVITATIONS = "telegram_invitations"
_POSTS = "editorial_forwarded_posts"


def upgrade() -> None:
    op.create_table(
        _INVITATIONS,
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), primary_key=True),
        sa.Column("token_digest", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("token_digest", name="uq_telegram_invitations_token_digest"),
        sa.CheckConstraint(
            "octet_length(token_digest) = 32", name="ck_telegram_invitations_token_digest"
        ),
    )
    op.create_table(
        _POSTS,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_name", sa.String(300)),
        sa.Column("url", sa.String(2048)),
        sa.Column("delivery_id", sa.BigInteger(), nullable=False),
        sa.Column("origin_chat_id", sa.BigInteger()),
        sa.Column("origin_message_id", sa.BigInteger()),
        sa.UniqueConstraint("delivery_id", name="uq_editorial_forwarded_posts_delivery"),
        sa.UniqueConstraint(
            "origin_chat_id", "origin_message_id", name="uq_editorial_forwarded_posts_origin"
        ),
        sa.CheckConstraint("delivery_id > 0", name="ck_editorial_forwarded_posts_delivery"),
        sa.CheckConstraint(
            "(origin_chat_id IS NULL AND origin_message_id IS NULL) OR "
            "(origin_chat_id IS NOT NULL AND origin_message_id IS NOT NULL "
            "AND origin_chat_id < 0 AND origin_message_id > 0)",
            name="ck_editorial_forwarded_posts_origin",
        ),
    )
    op.create_index("ix_editorial_forwarded_posts_received", _POSTS, ["received_at", "id"])


def downgrade() -> None:
    op.execute(
        "LOCK TABLE telegram_invitations, editorial_forwarded_posts IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM telegram_invitations)
                OR EXISTS (SELECT 1 FROM editorial_forwarded_posts)
            THEN
                RAISE EXCEPTION 'Нельзя удалить приглашения или карточки пересылок';
            END IF;
        END
        $$;
        """
    )
    op.drop_table(_POSTS)
    op.drop_table(_INVITATIONS)
