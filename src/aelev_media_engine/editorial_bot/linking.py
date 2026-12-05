import hashlib
import re
import secrets
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.editorial_bot.models import TelegramInvitation
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.jobs import as_utc
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit
from aelev_media_engine.security.api import BearerCredentials, _require_administrator
from aelev_media_engine.security.models import Actor, ActorRole, Role
from aelev_media_engine.worker import Clock

_INVITATION_LIFETIME = timedelta(minutes=15)
_START = re.compile(r"/start (aelev_[A-Za-z0-9_-]{43})")
_INVALID = "Ссылка недействительна. Запросите новое приглашение у администратора."


class InvitationResponse(BaseModel):
    url: str
    expires_at: datetime


async def _lock_actor(session: AsyncSession, actor_id: UUID) -> Actor | None:
    return await session.get(Actor, actor_id, with_for_update=True, populate_existing=True)


async def _unlinked_account(session: AsyncSession, actor_id: UUID) -> Actor | None:
    actor = await _lock_actor(session, actor_id)
    if actor is None or not actor.enabled or actor.telegram_user_id is not None:
        return None
    role = await session.scalar(
        select(ActorRole.role)
        .where(
            ActorRole.actor_id == actor_id,
            ActorRole.role.in_((Role.EDITOR, Role.ADMINISTRATOR)),
        )
        .limit(1)
    )
    return actor if role is not None else None


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


def invitation_token(text: object) -> str | None:
    match = _START.fullmatch(text) if isinstance(text, str) else None
    return match[1] if match is not None else None


async def accept_invitation(
    session: AsyncSession, user_id: int, token: str, *, now: datetime
) -> str:
    digest = _digest(token)
    actor_id = await session.scalar(
        select(TelegramInvitation.actor_id).where(TelegramInvitation.token_digest == digest)
    )
    if actor_id is None:
        return _INVALID
    actor = await _unlinked_account(session, actor_id)
    if actor is None:
        return _INVALID
    invitation = await session.get(TelegramInvitation, actor_id, populate_existing=True)
    if invitation is None or invitation.token_digest != digest or invitation.expires_at <= now:
        return _INVALID
    try:
        async with session.begin_nested():
            actor.telegram_user_id = user_id
            await session.flush()
    except IntegrityError:
        return "Этот аккаунт Telegram уже подключён. Обратитесь к администратору."
    await session.delete(invitation)
    record_audit(session, actor_id=actor_id, subject_id=actor_id, action="telegram.linked", now=now)
    return "Ваш аккаунт Telegram подключён к AELEV Media Engine."


async def issue_telegram_invitation(
    session: AsyncSession,
    admin: Principal,
    actor_id: UUID,
    settings: EditorialBotSettings,
    *,
    now: datetime,
) -> InvitationResponse:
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
    sessions: async_sessionmaker[AsyncSession], settings: EditorialBotSettings, *, clock: Clock
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/telegram", tags=["telegram"])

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

    return router
