import re
from datetime import timedelta
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body
from aelev_media_engine.editorial_bot.linking import (
    InvitationResponse,
    find_verified_telegram_request,
    issue_telegram_invitation,
    notify_telegram_access,
    take_telegram_access_request,
)
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import principal_for_actor, record_audit
from aelev_media_engine.security.account_email import InvitationMailer
from aelev_media_engine.security.api import (
    ActorResponse,
    BearerCredentials,
    Email,
    LoginName,
    Password,
    Roles,
    TelegramUsername,
    _actor_response,
    _rate_limit,
    _read_json,
    _require_administrator,
    create_actor_account,
    lock_actor_administration,
    password_pending,
    password_setup_code,
    require_api_session,
)
from aelev_media_engine.security.models import Actor, Role
from aelev_media_engine.security.sessions import (
    hash_password,
    revoke_actor_sessions,
    take_authentication_slots,
    verify_password,
)

_EMAIL_INVITATION_LIFETIME = timedelta(hours=24)


class AccountInvitation(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    login: LoginName | None = None
    email: Email | None = None
    telegram_username: TelegramUsername | None = None
    roles: Roles
    # Older clients can finish invitations from a page that was already open.
    channel: SkipJsonSchema[Literal["email", "telegram"] | None] = None
    telegram_request_id: SkipJsonSchema[UUID | None] = None

    @property
    def email_requested(self) -> bool:
        return self.email is not None and (
            self.channel != "telegram" or self.telegram_username is not None
        )

    @property
    def telegram_requested(self) -> bool:
        return self.telegram_username is not None or (
            self.channel == "telegram" and self.telegram_request_id is not None
        )

    @model_validator(mode="after")
    def require_recipient(self) -> Self:
        if not self.email_requested and not self.telegram_requested:
            raise ValueError("Укажите email или имя пользователя Telegram")
        if not self.telegram_requested and self.telegram_request_id is not None:
            raise ValueError("Запрос Telegram относится к приглашению в бот")
        if self.telegram_requested and not self.roles & {Role.EDITOR, Role.ADMINISTRATOR}:
            raise ValueError("Для бота нужна роль редактора или администратора")
        return self


class AccountInvitationResult(BaseModel):
    actor: ActorResponse
    email_accepted: bool | None = None
    telegram: InvitationResponse | None = None
    telegram_accepted: bool | None = None
    email_error: str | None = None
    telegram_error: str | None = None


async def _invitation_login(session: AsyncSession, data: AccountInvitation) -> str:
    if data.login is not None:
        return data.login
    contact = data.telegram_username or (data.email or "").partition("@")[0]
    base = re.sub(r"[^a-z0-9._-]", "-", contact).lstrip("._-")[:64]
    if len(base) < 3:
        base = "user"
    if await session.scalar(select(Actor.id).where(Actor.login == base)) is None:
        return base
    return f"{base[:55]}-{uuid4().hex[:8]}"


class ProfileResponse(BaseModel):
    login: str
    email: str | None
    roles: list[Role]
    telegram_user_id: str | None
    telegram_username: str | None


def _profile_response(account: Actor, roles: frozenset[Role]) -> ProfileResponse:
    return ProfileResponse(
        login=account.login,
        email=account.email,
        roles=sorted(roles),
        telegram_user_id=str(account.telegram_user_id) if account.telegram_user_id else None,
        telegram_username=account.telegram_username,
    )


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    login: LoginName | None = None
    email: Email | None = None
    current_password: Annotated[SecretStr, Field(min_length=1, max_length=256)]
    new_password: Password | None = None


def build_accounts_router(
    sessions: async_sessionmaker[AsyncSession],
    bot: EditorialBotSettings,
    *,
    bot_token: SecretStr | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/auth", tags=["authorization"])

    @router.post(
        "/actors/invitations",
        status_code=201,
        summary="Добавить и пригласить пользователя",
        openapi_extra=json_request_body(AccountInvitation),
    )
    async def invite_account(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> AccountInvitationResult:
        data = await _read_json(request, AccountInvitation)
        telegram = None
        telegram_id = None
        request_id = data.telegram_request_id if data.telegram_username is None else None
        bot_available = bot.bot_username is not None and bot.webhook_secret is not None
        async with sessions() as probe:
            now = utc_now()
            await _require_administrator(probe, request, bearer, now=now, mutation=True)
            if data.telegram_username is not None and bot_available and bot_token is not None:
                request_id = await find_verified_telegram_request(
                    probe, data.telegram_username, bot_token, now=now
                )
        mailer = None
        email_error = None
        if data.email_requested:
            try:
                mailer = InvitationMailer.configured()
            except HTTPException as error:
                email_error = str(error.detail)
        if request_id is not None and not (bot_available and bot_token is not None):
            raise HTTPException(503, "Отправка сообщений бота редакции ещё не настроена")
        try:
            async with sessions.begin() as session:
                await lock_actor_administration(session)
                now = utc_now()
                admin = await _require_administrator(
                    session, request, bearer, now=now, mutation=True
                )
                if (
                    data.telegram_username
                    and await session.scalar(
                        select(Actor.id)
                        .where(Actor.enabled, Actor.telegram_username == data.telegram_username)
                        .limit(1)
                    )
                    is not None
                ):
                    raise HTTPException(409, "Пользователь с этим именем Telegram уже добавлен")
                code, marker = password_setup_code(now, lifetime=_EMAIL_INVITATION_LIFETIME)
                if request_id is not None:
                    telegram_id = await take_telegram_access_request(
                        session, request_id, now=now, username=data.telegram_username
                    )
                actor = await create_actor_account(
                    session,
                    admin,
                    login=await _invitation_login(session, data),
                    email=data.email,
                    telegram_username=data.telegram_username,
                    hashed_password=marker if mailer else "",
                    telegram_user_id=telegram_id,
                    roles=data.roles,
                    now=now,
                )
                if data.telegram_requested and bot_available and telegram_id is None:
                    telegram = await issue_telegram_invitation(
                        session, admin, actor.actor_id, bot, now=now
                    )
        except IntegrityError:
            raise HTTPException(409, "Логин, email или аккаунт Telegram уже используется") from None
        accepted = None
        if mailer is not None and data.email is not None:
            accepted = await mailer.send(
                email=data.email, login=actor.login, roles=actor.roles, code=code.get_secret_value()
            )
        telegram_accepted = None
        if telegram_id is not None and bot_token is not None:
            telegram_accepted = await notify_telegram_access(bot_token, telegram_id, actor.roles)
        response.headers["Cache-Control"] = "no-store"
        return AccountInvitationResult(
            actor=actor,
            email_accepted=accepted,
            email_error=email_error,
            telegram=telegram,
            telegram_accepted=telegram_accepted,
            telegram_error=(
                "Бот редакции ещё не настроен."
                if data.telegram_requested and not bot_available
                else None
            ),
        )

    @router.post("/actors/{actor_id}/email-invitation", summary="Повторно пригласить по email")
    async def repeat_email_invitation(
        actor_id: UUID, request: Request, response: Response, bearer: BearerCredentials
    ) -> AccountInvitationResult:
        now = utc_now()
        async with sessions() as probe:
            await _require_administrator(probe, request, bearer, now=now, mutation=True)
        if not await take_authentication_slots(
            sessions, [(f"email-invitation/{actor_id}", 2)], now=now
        ):
            raise _rate_limit()
        mailer = InvitationMailer.configured()
        async with sessions.begin() as session:
            admin = await _require_administrator(session, request, bearer, now=now, mutation=True)
            account = await session.get(Actor, actor_id, with_for_update=True)
            if account is None:
                raise HTTPException(404, "Учётная запись не найдена")
            if (
                not account.enabled
                or not password_pending(account.password_hash)
                or not account.email
            ):
                raise HTTPException(
                    409, "Для приглашения нужна активная учётная запись с email и без пароля"
                )
            code, account.password_hash = password_setup_code(
                now, lifetime=_EMAIL_INVITATION_LIFETIME
            )
            actor = _actor_response(await principal_for_actor(session, account), account=account)
            record_audit(
                session,
                actor_id=admin.actor_id,
                subject_id=actor_id,
                action="actor.email_invited",
                now=now,
            )
        accepted = await mailer.send(
            email=account.email, login=actor.login, roles=actor.roles, code=code.get_secret_value()
        )
        response.headers["Cache-Control"] = "no-store"
        return AccountInvitationResult(actor=actor, email_accepted=accepted)

    @router.get("/profile", summary="Открыть свой профиль")
    async def profile(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> ProfileResponse:
        async with sessions() as session:
            _, principal = await require_api_session(
                session, request, bearer, now=utc_now(), mutation=False
            )
            account = await session.get(Actor, principal.actor_id)
            assert account is not None
            result = _profile_response(account, principal.roles)
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.patch(
        "/profile",
        summary="Изменить свой логин, email или пароль",
        openapi_extra=json_request_body(ProfileUpdate),
    )
    async def update_profile(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> ProfileResponse:
        data = await _read_json(request, ProfileUpdate)
        now = utc_now()
        async with sessions() as probe:
            _, principal = await require_api_session(probe, request, bearer, now=now, mutation=True)
            account = await probe.get(Actor, principal.actor_id)
            assert account is not None
            stored = account.password_hash
        if not await take_authentication_slots(
            sessions, [(f"profile-password/{principal.actor_id}", 5)], now=now
        ):
            raise _rate_limit()
        if not await verify_password(data.current_password, stored):
            raise HTTPException(403, "Текущий пароль неверен")
        new_hash = await hash_password(data.new_password) if data.new_password is not None else None
        try:
            async with sessions.begin() as session:
                account = await session.get(Actor, principal.actor_id, with_for_update=True)
                if account is None or account.password_hash != stored:
                    raise HTTPException(409, "Пароль изменился. Повторите вход.")
                await require_api_session(session, request, bearer, now=utc_now(), mutation=True)
                if data.login is not None:
                    account.login = data.login.lower()
                if "email" in data.model_fields_set:
                    account.email = data.email
                if new_hash is not None:
                    account.password_hash = new_hash
                    await revoke_actor_sessions(session, account.id, now=now)
                record_audit(
                    session,
                    actor_id=account.id,
                    subject_id=account.id,
                    action="actor.profile_updated",
                    now=now,
                )
                updated_principal = await principal_for_actor(session, account)
                result = _profile_response(account, updated_principal.roles)
        except IntegrityError:
            raise HTTPException(409, "Логин или email уже используется") from None
        response.headers["Cache-Control"] = "no-store"
        return result

    return router
