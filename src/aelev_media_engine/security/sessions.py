import asyncio
import hashlib
import re
import secrets
from collections.abc import Sequence
from datetime import datetime, timedelta
from threading import BoundedSemaphore
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import case, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.security.access import Principal, principal_for_actor
from aelev_media_engine.security.models import Actor, AuthenticationLimit, SessionKind, WebSession

SESSION_COOKIE = "__Host-aelev-session"
CSRF_COOKIE = "__Host-aelev-csrf"
CSRF_HEADER = "X-AELEV-CSRF"
SESSION_LIFETIME = timedelta(hours=12)
BEARER_LIFETIME = timedelta(minutes=15)
ATTEMPT_WINDOW = timedelta(minutes=1)

_HASH_PREFIX = "scrypt-1"
_SCRYPT_SLOTS = BoundedSemaphore(2)
_TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")


def _derive_password(password: str, salt: bytes) -> bytes:
    with _SCRYPT_SLOTS:
        return hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=2**15, r=8, p=3, dklen=32, maxmem=64 * 1024**2
        )


async def hash_password(password: SecretStr) -> str:
    salt = secrets.token_bytes(16)
    digest = await asyncio.to_thread(_derive_password, password.get_secret_value(), salt)
    return f"{_HASH_PREFIX}${salt.hex()}${digest.hex()}"


async def verify_password(password: SecretStr, stored_hash: str | None) -> bool:
    salt, digest, valid = bytes(16), bytes(32), False
    if stored_hash is not None:
        try:
            prefix, salt_hex, digest_hex = stored_hash.split("$")
            candidate_salt, candidate_digest = bytes.fromhex(salt_hex), bytes.fromhex(digest_hex)
            if prefix == _HASH_PREFIX and len(candidate_salt) == 16 and len(candidate_digest) == 32:
                salt, digest, valid = candidate_salt, candidate_digest, True
        except ValueError:
            pass
    derived = await asyncio.to_thread(_derive_password, password.get_secret_value(), salt)
    return secrets.compare_digest(digest, derived) and valid


def token_digest(value: str | None) -> bytes | None:
    if value is None or _TOKEN_FORMAT.fullmatch(value) is None:
        return None
    return hashlib.sha256(value.encode("ascii")).digest()


async def take_authentication_slots(
    sessions: async_sessionmaker[AsyncSession],
    scopes: Sequence[tuple[str, int]],
    *,
    now: datetime,
    window: timedelta = ATTEMPT_WINDOW,
) -> bool:
    async with sessions.begin() as session:
        await session.execute(
            delete(AuthenticationLimit).where(AuthenticationLimit.expires_at <= now)
        )
        for scope, limit in scopes:
            key = hashlib.sha256(scope.encode("utf-8")).digest()
            expires_at = now + window
            statement = insert(AuthenticationLimit).values(
                key=key, attempts=1, expires_at=expires_at
            )
            expired = AuthenticationLimit.expires_at <= now
            consumed = await session.scalar(
                statement.on_conflict_do_update(
                    index_elements=[AuthenticationLimit.key],
                    set_={
                        "attempts": case((expired, 1), else_=AuthenticationLimit.attempts + 1),
                        "expires_at": case(
                            (expired, expires_at), else_=AuthenticationLimit.expires_at
                        ),
                    },
                    where=expired | (AuthenticationLimit.attempts < limit),
                ).returning(AuthenticationLimit.attempts)
            )
            if consumed is None:
                return False
    return True


async def issue_session(
    session: AsyncSession, actor_id: UUID, previous_token: str | None, *, now: datetime
) -> tuple[str, str]:
    csrf = secrets.token_urlsafe(32)
    previous_digest = token_digest(previous_token)
    if previous_digest is not None:
        await session.execute(
            update(WebSession)
            .where(
                WebSession.token_digest == previous_digest,
                WebSession.kind == SessionKind.BROWSER,
                WebSession.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
    token = await _issue_session(session, actor_id, SessionKind.BROWSER, csrf=csrf, now=now)
    return token, csrf


async def issue_bearer_token(
    session: AsyncSession, actor_id: UUID, *, now: datetime, telegram_user_id: int | None = None
) -> str:
    return await _issue_session(
        session, actor_id, SessionKind.BEARER, csrf=None, now=now, telegram_user_id=telegram_user_id
    )


async def _issue_session(
    session: AsyncSession,
    actor_id: UUID,
    kind: SessionKind,
    *,
    csrf: str | None,
    now: datetime,
    telegram_user_id: int | None = None,
) -> str:
    token = secrets.token_urlsafe(32)
    lifetime = BEARER_LIFETIME if kind is SessionKind.BEARER else SESSION_LIFETIME
    await session.execute(delete(WebSession).where(WebSession.expires_at <= now))
    session.add(
        WebSession(
            token_digest=hashlib.sha256(token.encode("ascii")).digest(),
            kind=kind.value,
            csrf_digest=token_digest(csrf),
            actor_id=actor_id,
            telegram_user_id=telegram_user_id,
            created_at=now,
            expires_at=now + lifetime,
        )
    )
    return token


async def resolve_session(
    session: AsyncSession, token: str | None, *, now: datetime, kind: SessionKind
) -> tuple[WebSession, Principal] | None:
    digest = token_digest(token)
    if digest is None:
        return None
    result = (
        await session.execute(
            select(WebSession, Actor)
            .join(Actor, Actor.id == WebSession.actor_id)
            .where(
                WebSession.token_digest == digest,
                WebSession.kind == kind,
                WebSession.revoked_at.is_(None),
                WebSession.expires_at > now,
                Actor.enabled.is_(True),
            )
        )
    ).one_or_none()
    if result is None:
        return None
    web_session, actor = result
    if (
        web_session.telegram_user_id is not None
        and web_session.telegram_user_id != actor.telegram_user_id
    ):
        return None
    return web_session, await principal_for_actor(session, actor)


def valid_csrf(web_session: WebSession, supplied_token: str | None) -> bool:
    supplied_digest = token_digest(supplied_token)
    return (
        supplied_digest is not None
        and web_session.csrf_digest is not None
        and secrets.compare_digest(web_session.csrf_digest, supplied_digest)
    )


async def revoke_session(session: AsyncSession, token: bytes, *, now: datetime) -> bool:
    revoked = await session.scalar(
        update(WebSession)
        .where(WebSession.token_digest == token, WebSession.revoked_at.is_(None))
        .values(revoked_at=now)
        .returning(WebSession.token_digest)
    )
    return revoked is not None


async def revoke_actor_sessions(
    session: AsyncSession, actor_id: UUID, *, now: datetime, telegram_only: bool = False
) -> None:
    statement = update(WebSession).where(
        WebSession.actor_id == actor_id, WebSession.revoked_at.is_(None)
    )
    if telegram_only:
        statement = statement.where(WebSession.telegram_user_id.is_not(None))
    await session.execute(statement.values(revoked_at=now))
