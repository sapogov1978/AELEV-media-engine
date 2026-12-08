from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base


class Role(StrEnum):
    OPERATOR = "operator"
    EDITOR = "editor"
    ADMINISTRATOR = "administrator"


ROLE_LABELS = {
    Role.OPERATOR: "Оператор",
    Role.EDITOR: "Редактор",
    Role.ADMINISTRATOR: "Администратор",
}
EDITOR_ROLES = (Role.EDITOR, Role.ADMINISTRATOR)


class Actor(Base):
    __tablename__ = "actors"
    __table_args__ = (
        UniqueConstraint("login", name="uq_actors_login"),
        UniqueConstraint("email", name="uq_actors_email"),
        UniqueConstraint("telegram_user_id", name="uq_actors_telegram_user_id"),
        CheckConstraint("login ~ '^[a-z0-9][a-z0-9._-]{2,63}$'", name="ck_actors_login"),
        CheckConstraint("telegram_user_id > 0", name="ck_actors_telegram_user_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(64))
    email: Mapped[str | None] = mapped_column(String(254))
    password_hash: Mapped[str] = mapped_column(String(160))
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger)
    telegram_username: Mapped[str | None] = mapped_column(String(32))
    enabled: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ActorRole(Base):
    __tablename__ = "actor_roles"

    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"), primary_key=True)
    role: Mapped[Role] = mapped_column(
        Enum(
            Role,
            values_callable=lambda roles: [role.value for role in roles],
            native_enum=False,
            create_constraint=True,
            name="ck_actor_roles_role",
        ),
        primary_key=True,
    )


class SessionKind(StrEnum):
    BROWSER = "browser"
    BEARER = "bearer"


class WebSession(Base):
    __tablename__ = "web_sessions"
    __table_args__ = (
        CheckConstraint("octet_length(token_digest) = 32", name="ck_web_sessions_token_digest"),
        CheckConstraint("octet_length(csrf_digest) = 32", name="ck_web_sessions_csrf_digest"),
        CheckConstraint("expires_at > created_at", name="ck_web_sessions_expiry"),
        CheckConstraint(
            "(kind = 'browser' AND csrf_digest IS NOT NULL) "
            "OR (kind = 'bearer' AND csrf_digest IS NULL)",
            name="ck_web_sessions_kind",
        ),
        Index("ix_web_sessions_actor", "actor_id"),
        Index("ix_web_sessions_expiry", "expires_at"),
    )

    token_digest: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    actor_id: Mapped[UUID] = mapped_column(ForeignKey("actors.id"))
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(7), server_default=SessionKind.BROWSER.value)
    csrf_digest: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthenticationLimit(Base):
    __tablename__ = "authentication_limits"
    __table_args__ = (
        CheckConstraint("octet_length(key) = 32", name="ck_authentication_limits_key"),
        CheckConstraint("attempts > 0", name="ck_authentication_limits_attempts"),
        Index("ix_authentication_limits_expiry", "expires_at"),
    )

    key: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    attempts: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Credential(Base):
    __tablename__ = "credentials"
    __table_args__ = (
        CheckConstraint(
            "length(provider) > 0 AND length(account) > 0 AND length(operation) > 0",
            name="ck_credentials_scope",
        ),
        CheckConstraint(
            "(revoked_at IS NULL AND nonce IS NOT NULL AND ciphertext IS NOT NULL "
            "AND octet_length(nonce) = 12 AND octet_length(ciphertext) > 16) "
            "OR (revoked_at IS NOT NULL AND nonce IS NULL AND ciphertext IS NULL)",
            name="ck_credentials_revocation",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(80))
    account: Mapped[str] = mapped_column(String(160))
    operation: Mapped[str] = mapped_column(String(80))
    key_version: Mapped[str] = mapped_column(String(64))
    nonce: Mapped[bytes | None] = mapped_column(LargeBinary)
    ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SecurityAudit(Base):
    __tablename__ = "security_audit"
    __table_args__ = (Index("ix_security_audit_subject", "subject_id", "occurred_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("actors.id"))
    subject_id: Mapped[UUID]
    action: Mapped[str] = mapped_column(String(48))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
