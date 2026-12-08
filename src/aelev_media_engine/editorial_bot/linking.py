import hashlib
import re
import secrets
from collections.abc import Mapping
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, JsonValue, SecretStr
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial_bot.models import TelegramAccessRequest, TelegramInvitation
from aelev_media_engine.editorial_bot.photo_transport import (
    EditorialBotTransportError,
    read_private_chat_username,
    send_private_notice,
)
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.jobs import as_utc
from aelev_media_engine.security.access import (
    Action,
    Principal,
    authorize,
    principal_for_actor,
    record_audit,
)
from aelev_media_engine.security.api import (
    BearerCredentials,
    _require_administrator,
    normalize_telegram_username,
    require_api_session,
)
from aelev_media_engine.security.models import ROLE_LABELS, Actor, ActorRole, Role
from aelev_media_engine.security.sessions import revoke_actor_sessions
from aelev_media_engine.worker import Clock

_INVITATION_LIFETIME = timedelta(minutes=15)
_ACCESS_REQUEST_LIFETIME = timedelta(days=7)
_START = re.compile(r"/start (aelev_[A-Za-z0-9_-]{43})")
_INVALID = "Ссылка недействительна. Запросите новое приглашение у администратора."
ACCESS_REQUEST_CALLBACK = "request-access"


class InvitationResponse(BaseModel):
    url: str
    expires_at: datetime


class AccessRequestResponse(BaseModel):
    id: UUID
    display_name: str
    username: str | None
    expires_at: datetime


async def request_telegram_access(
    session: AsyncSession, user_id: int, sender: Mapping[str, JsonValue], *, now: datetime
) -> None:
    linked = await session.scalar(select(Actor.id).where(Actor.telegram_user_id == user_id))
    if linked is not None:
        return
    name = " ".join(
        value.strip()
        for field in ("first_name", "last_name")
        if isinstance(value := sender.get(field), str)
    ).strip()
    values = {
        "display_name": name[:160] or "Пользователь Telegram",
        "username": normalize_telegram_username(sender.get("username")),
        "expires_at": now + _ACCESS_REQUEST_LIFETIME,
    }
    await session.execute(
        delete(TelegramAccessRequest).where(TelegramAccessRequest.expires_at <= now)
    )
    statement = insert(TelegramAccessRequest).values(id=uuid4(), telegram_user_id=user_id, **values)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[TelegramAccessRequest.telegram_user_id], set_=values
        )
    )


async def find_verified_telegram_request(
    session: AsyncSession, username: str, token: SecretStr, *, now: datetime
) -> UUID | None:
    candidates = await session.execute(
        select(TelegramAccessRequest.id, TelegramAccessRequest.telegram_user_id)
        .where(
            func.lower(TelegramAccessRequest.username) == username,
            TelegramAccessRequest.expires_at > now,
        )
        .limit(2)
    )
    rows = candidates.all()
    if len(rows) != 1:
        return None
    request_id, user_id = rows[0]
    try:
        actual = await read_private_chat_username(token, user_id)
    except EditorialBotTransportError:
        return None
    return request_id if normalize_telegram_username(actual) == username else None


async def take_telegram_access_request(
    session: AsyncSession, request_id: UUID, *, now: datetime, username: str | None = None
) -> int:
    contact = await session.get(TelegramAccessRequest, request_id, with_for_update=True)
    if (
        contact is None
        or contact.expires_at <= now
        or (username is not None and normalize_telegram_username(contact.username) != username)
    ):
        raise HTTPException(409, "Запрос Telegram устарел. Попросите пользователя открыть бот.")
    await session.delete(contact)
    return contact.telegram_user_id


def _linked_message(roles: list[Role] | frozenset[Role]) -> str:
    names = ", ".join(ROLE_LABELS[role] for role in sorted(roles))
    return f"Ваш аккаунт Telegram подключён к AELEV Media Engine.\nНазначенные роли: {names}."


async def notify_telegram_access(
    token: SecretStr, user_id: int, roles: list[Role] | frozenset[Role], *, login: str
) -> bool:
    answer: dict[str, JsonValue] = {
        "method": "sendMessage",
        "chat_id": user_id,
        "text": (
            f"{_linked_message(roles)}\nЛогин веб-панели: {login}.\n\n"
            "Нажмите /menu, чтобы открыть разделы редакции."
        ),
    }
    try:
        await send_private_notice(token, user_id, answer)
    except EditorialBotTransportError:
        return False
    return True


async def _lock_actor(session: AsyncSession, actor_id: UUID) -> Actor | None:
    return await session.get(Actor, actor_id, with_for_update=True, populate_existing=True)


async def _unlinked_account(session: AsyncSession, actor_id: UUID) -> Actor | None:
    actor = await _lock_actor(session, actor_id)
    if actor is None or not actor.enabled or actor.telegram_user_id is not None:
        return None
    role = await session.scalar(
        select(ActorRole.role).where(ActorRole.actor_id == actor_id).limit(1)
    )
    return actor if role is not None else None


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


def invitation_token(text: object) -> str | None:
    match = _START.fullmatch(text) if isinstance(text, str) else None
    return match[1] if match is not None else None


async def accept_invitation(
    session: AsyncSession,
    user_id: int,
    token: str,
    *,
    now: datetime,
    sender_username: object = None,
) -> str:
    digest = _digest(token)
    actor_id = await session.scalar(
        select(TelegramInvitation.actor_id).where(TelegramInvitation.token_digest == digest)
    )
    if actor_id is None:
        return _INVALID
    pending = await session.scalar(
        select(TelegramAccessRequest)
        .where(TelegramAccessRequest.telegram_user_id == user_id)
        .with_for_update()
    )
    actor = await _unlinked_account(session, actor_id)
    if actor is None:
        return _INVALID
    invitation = await session.get(TelegramInvitation, actor_id, populate_existing=True)
    if invitation is None or invitation.token_digest != digest or invitation.expires_at <= now:
        return _INVALID
    username = normalize_telegram_username(sender_username)
    if actor.telegram_username is not None and actor.telegram_username != username:
        return "Откройте ссылку из аккаунта Telegram, для которого выдано приглашение."
    try:
        async with session.begin_nested():
            actor.telegram_user_id = user_id
            actor.telegram_username = username
            await session.flush()
    except IntegrityError:
        return "Этот аккаунт Telegram уже подключён. Обратитесь к администратору."
    await session.delete(invitation)
    if pending is not None:
        await session.delete(pending)
    record_audit(session, actor_id=actor_id, subject_id=actor_id, action="telegram.linked", now=now)
    principal = await principal_for_actor(session, actor)
    return _linked_message(principal.roles)


async def issue_telegram_invitation(
    session: AsyncSession,
    admin: Principal,
    actor_id: UUID,
    settings: EditorialBotSettings,
    *,
    now: datetime,
) -> InvitationResponse:
    if admin.actor_id != actor_id:
        authorize(admin, Action.MANAGE_ACTORS)
    if not settings.bot_username or settings.webhook_secret is None:
        raise HTTPException(503, "Бот редакции ещё не настроен")
    if await _unlinked_account(session, actor_id) is None:
        raise HTTPException(409, "Выберите активного редактора или администратора без Telegram")
    token = "aelev_" + secrets.token_urlsafe(32)
    digest = _digest(token)
    expires_at = now + _INVITATION_LIFETIME
    invitation = await session.get(TelegramInvitation, actor_id)
    if invitation is None:
        session.add(
            TelegramInvitation(actor_id=actor_id, token_digest=digest, expires_at=expires_at)
        )
    else:
        invitation.token_digest = digest
        invitation.expires_at = expires_at
    record_audit(
        session, actor_id=admin.actor_id, subject_id=actor_id, action="telegram.invited", now=now
    )
    return InvitationResponse(
        url=f"https://t.me/{settings.bot_username}?start={token}", expires_at=expires_at
    )


async def revoke_telegram_invitation(
    session: AsyncSession, admin: Principal, actor_id: UUID, *, now: datetime
) -> None:
    authorize(admin, Action.MANAGE_ACTORS)
    if await _lock_actor(session, actor_id) is None:
        raise HTTPException(404, "Учётная запись не найдена")
    invitation = await session.get(TelegramInvitation, actor_id)
    if invitation is not None:
        await session.delete(invitation)
        record_audit(
            session,
            actor_id=admin.actor_id,
            subject_id=actor_id,
            action="telegram.invitation_revoked",
            now=now,
        )


def build_linking_router(
    sessions: async_sessionmaker[AsyncSession],
    settings: EditorialBotSettings,
    *,
    clock: Clock,
    bot_token: SecretStr | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/telegram", tags=["telegram"])

    @router.get("/access-requests", summary="Найти пользователей, которые запросили доступ")
    async def access_requests(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> list[AccessRequestResponse]:
        now = as_utc(clock())
        async with sessions() as session:
            await _require_administrator(session, request, bearer, now=now, mutation=False)
            linked = (
                select(Actor.id)
                .where(Actor.telegram_user_id == TelegramAccessRequest.telegram_user_id)
                .exists()
            )
            pending = await session.scalars(
                select(TelegramAccessRequest)
                .where(TelegramAccessRequest.expires_at > now, ~linked)
                .order_by(TelegramAccessRequest.expires_at.desc())
                .limit(100)
            )
            result = [
                AccessRequestResponse.model_validate(item, from_attributes=True) for item in pending
            ]
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.post("/accounts/{actor_id}/notification", summary="Уведомить о доступе в Telegram")
    async def notify(
        actor_id: UUID, request: Request, response: Response, bearer: BearerCredentials
    ) -> dict[str, bool]:
        now = as_utc(clock())
        async with sessions() as session:
            await _require_administrator(session, request, bearer, now=now, mutation=True)
            actor = await session.get(Actor, actor_id)
            if actor is None or not actor.enabled or actor.telegram_user_id is None:
                raise HTTPException(409, "Для уведомления нужен активный пользователь с Telegram")
            principal = await principal_for_actor(session, actor)
            if not principal.roles:
                raise HTTPException(409, "Для бота нужна роль в редакции")
        if bot_token is None:
            raise HTTPException(503, "Отправка сообщений бота редакции ещё не настроена")
        response.headers["Cache-Control"] = "no-store"
        return {
            "accepted": await notify_telegram_access(
                bot_token, actor.telegram_user_id, principal.roles, login=principal.login
            )
        }

    @router.post(
        "/accounts/{actor_id}/invitation",
        status_code=201,
        summary="Пригласить пользователя в бот Telegram",
        description=(
            "Передайте ссылку редактору или администратору лично. Она действует 15 минут. "
            "Новая ссылка отменяет предыдущую."
        ),
    )
    async def invite(
        actor_id: UUID, request: Request, response: Response, bearer: BearerCredentials
    ) -> InvitationResponse:
        now = as_utc(clock())
        async with sessions.begin() as session:
            admin = await _require_administrator(session, request, bearer, now=now, mutation=True)
            invitation = await issue_telegram_invitation(
                session, admin, actor_id, settings, now=now
            )
        response.headers["Cache-Control"] = "no-store"
        return invitation

    @router.delete(
        "/accounts/{actor_id}/invitation",
        status_code=204,
        summary="Отозвать приглашение в Telegram",
    )
    async def revoke(actor_id: UUID, request: Request, bearer: BearerCredentials) -> Response:
        now = as_utc(clock())
        async with sessions.begin() as session:
            admin = await _require_administrator(session, request, bearer, now=now, mutation=True)
            await revoke_telegram_invitation(session, admin, actor_id, now=now)
        return Response(status_code=204)

    @router.post("/profile/invitation", status_code=201, summary="Подключить свой Telegram")
    async def invite_self(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> InvitationResponse:
        now = as_utc(clock())
        async with sessions.begin() as session:
            _, principal = await require_api_session(
                session, request, bearer, now=now, mutation=True
            )
            invitation = await issue_telegram_invitation(
                session, principal, principal.actor_id, settings, now=now
            )
        response.headers["Cache-Control"] = "no-store"
        return invitation

    @router.delete("/profile", status_code=204, summary="Отвязать свой Telegram")
    async def unlink_self(request: Request, bearer: BearerCredentials) -> Response:
        now = as_utc(clock())
        async with sessions.begin() as session:
            _, principal = await require_api_session(
                session, request, bearer, now=now, mutation=True
            )
            actor = await _lock_actor(session, principal.actor_id)
            if actor is not None and actor.enabled:
                invitation = await session.get(TelegramInvitation, actor.id)
                if invitation is not None:
                    await session.delete(invitation)
                if actor.telegram_user_id is not None:
                    await revoke_actor_sessions(session, actor.id, now=now, telegram_only=True)
                    actor.telegram_user_id = None
                    actor.telegram_username = None
                    record_audit(
                        session,
                        actor_id=actor.id,
                        subject_id=actor.id,
                        action="telegram.unlinked",
                        now=now,
                    )
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return router
