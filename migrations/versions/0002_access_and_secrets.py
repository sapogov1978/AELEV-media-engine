"""Акторы, веб-сессии и ссылки на зашифрованные учётные данные."""

import sqlalchemy as sa
from alembic import op

revision = "0002_access_and_secrets"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "actors",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("login", sa.String(64), nullable=False),
        sa.Column("password_hash", sa.String(160), nullable=False),
        sa.Column("telegram_user_id", sa.BigInteger()),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("login", name="uq_actors_login"),
        sa.UniqueConstraint("telegram_user_id", name="uq_actors_telegram_user_id"),
        sa.CheckConstraint("login ~ '^[a-z0-9][a-z0-9._-]{2,63}$'", name="ck_actors_login"),
        sa.CheckConstraint("telegram_user_id > 0", name="ck_actors_telegram_user_id"),
    )
    op.create_table(
        "actor_roles",
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), primary_key=True),
        sa.Column(
            "role",
            sa.Enum(
                "author",
                "editor",
                "administrator",
                native_enum=False,
                create_constraint=True,
                name="ck_actor_roles_role",
            ),
            primary_key=True,
        ),
    )
    op.create_table(
        "web_sessions",
        sa.Column("token_digest", sa.LargeBinary(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("csrf_digest", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("octet_length(token_digest) = 32", name="ck_web_sessions_token_digest"),
        sa.CheckConstraint("octet_length(csrf_digest) = 32", name="ck_web_sessions_csrf_digest"),
        sa.CheckConstraint("expires_at > created_at", name="ck_web_sessions_expiry"),
    )
    op.create_index("ix_web_sessions_actor", "web_sessions", ["actor_id"])
    op.create_index("ix_web_sessions_expiry", "web_sessions", ["expires_at"])
    op.create_table(
        "authentication_limits",
        sa.Column("key", sa.LargeBinary(), primary_key=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("octet_length(key) = 32", name="ck_authentication_limits_key"),
        sa.CheckConstraint("attempts > 0", name="ck_authentication_limits_attempts"),
    )
    op.create_index("ix_authentication_limits_expiry", "authentication_limits", ["expires_at"])
    op.create_table(
        "credentials",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.String(80), nullable=False),
        sa.Column("account", sa.String(160), nullable=False),
        sa.Column("operation", sa.String(80), nullable=False),
        sa.Column("key_version", sa.String(64), nullable=False),
        sa.Column("nonce", sa.LargeBinary()),
        sa.Column("ciphertext", sa.LargeBinary()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "length(provider) > 0 AND length(account) > 0 AND length(operation) > 0",
            name="ck_credentials_scope",
        ),
        sa.CheckConstraint(
            "(revoked_at IS NULL AND nonce IS NOT NULL AND ciphertext IS NOT NULL "
            "AND octet_length(nonce) = 12 AND octet_length(ciphertext) > 16) "
            "OR (revoked_at IS NOT NULL AND nonce IS NULL AND ciphertext IS NULL)",
            name="ck_credentials_revocation",
        ),
    )
    op.create_table(
        "security_audit",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("actors.id")),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(48), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_security_audit_subject", "security_audit", ["subject_id", "occurred_at"])


def downgrade() -> None:
    op.drop_index("ix_security_audit_subject", table_name="security_audit")
    op.drop_table("security_audit")
    op.drop_table("credentials")
    op.drop_index("ix_authentication_limits_expiry", table_name="authentication_limits")
    op.drop_table("authentication_limits")
    op.drop_index("ix_web_sessions_expiry", table_name="web_sessions")
    op.drop_index("ix_web_sessions_actor", table_name="web_sessions")
    op.drop_table("web_sessions")
    op.drop_table("actor_roles")
    op.drop_table("actors")
