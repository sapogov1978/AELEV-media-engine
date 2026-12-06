from datetime import datetime
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base


class TelegramAccessRequest(Base):
    __tablename__ = "telegram_access_requests"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    display_name: Mapped[str] = mapped_column(String(160))
    username: Mapped[str | None] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramInvitation(Base):
    __tablename__ = "telegram_invitations"
    __table_args__ = (
        UniqueConstraint("token_digest", name="uq_telegram_invitations_token_digest"),
        CheckConstraint(
            "octet_length(token_digest) = 32", name="ck_telegram_invitations_token_digest"
        ),
    )

    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"), primary_key=True)
    token_digest: Mapped[bytes] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EditorialBotInput(Base):
    __tablename__ = "editorial_bot_inputs"
    __table_args__ = (
        UniqueConstraint("id", name="uq_editorial_bot_inputs_id"),
        CheckConstraint("action <> ''", name="ck_editorial_bot_inputs_action"),
        CheckConstraint("jsonb_typeof(data) = 'object'", name="ck_editorial_bot_inputs_data"),
    )

    actor_id: Mapped[UUID] = mapped_column(
        ForeignKey("actors.id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[UUID]
    action: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict[str, JsonValue]] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ForwardedPost(Base):
    __tablename__ = "editorial_forwarded_posts"
    __table_args__ = (
        UniqueConstraint("delivery_id", name="uq_editorial_forwarded_posts_delivery"),
        UniqueConstraint(
            "origin_chat_id", "origin_message_id", name="uq_editorial_forwarded_posts_origin"
        ),
        CheckConstraint("delivery_id > 0", name="ck_editorial_forwarded_posts_delivery"),
        CheckConstraint(
            "(origin_chat_id IS NULL AND origin_message_id IS NULL) OR "
            "(origin_chat_id IS NOT NULL AND origin_message_id IS NOT NULL "
            "AND origin_chat_id < 0 AND origin_message_id > 0)",
            name="ck_editorial_forwarded_posts_origin",
        ),
        Index("ix_editorial_forwarded_posts_received", "received_at", "id"),
        Index("ix_editorial_forwarded_posts_url_date", "url", "published_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    owner_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_name: Mapped[str | None] = mapped_column(String(300))
    url: Mapped[str | None] = mapped_column(String(2048))
    delivery_id: Mapped[int | None] = mapped_column(BigInteger)
    origin_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    origin_message_id: Mapped[int | None] = mapped_column(BigInteger)
