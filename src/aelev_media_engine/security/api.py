import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.api_docs import json_request_body
from aelev_media_engine.editorial_bot.models import TelegramInvitation
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.access import (
    MAX_TELEGRAM_USER_ID,
    Action,
    AuthorizationError,
    Principal,
    authorize,
    principal_for_actor,
    record_audit,
)
from aelev_media_engine.security.models import Actor, ActorRole, Role, SessionKind, WebSession
from aelev_media_engine.security.sessions import (
    BEARER_LIFETIME,
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    SESSION_LIFETIME,
    hash_password,
    issue_bearer_token,
    issue_session,
    resolve_session,
    revoke_actor_sessions,
    revoke_session,
    take_authentication_slots,
    valid_csrf,
    verify_password,
)

_MAX_JSON_BYTES = 16 * 1024
# Один замок для инициализации и проверок, сохраняющих действующего администратора.
_ACTOR_ADMIN_LOCK = 0x4145_4C45_564D_4544

_ROLE_DESCRIPTIONS = {
    Role.AUTHOR: "создаёт материалы и редактирует собственные",
    Role.EDITOR: "ведёт редакцию, управляет источниками и площадками, согласует публикации",
    Role.ADMINISTRATOR: "управляет пользователями и настройками, просматривает отчёты",
}
_ROLE_CHOICES = "**Роли Media Engine**\n\n" + "\n".join(
    f"- `{role.value}` — {_ROLE_DESCRIPTIONS[role]}." for role in Role
)
_ROLE_REPLACEMENT = (
    "Переданный массив `roles` заменяет весь набор ролей пользователя. "
    "Чтобы сохранить роли, опустите поле."
)

type LoginName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")]
type Password = Annotated[SecretStr, Field(min_length=12, max_length=256)]
type TelegramID = Annotated[int, Field(gt=0, le=MAX_TELEGRAM_USER_ID)]
type Roles = Annotated[frozenset[Role], Field(min_length=1, description=_ROLE_CHOICES)]
BearerCredentials = Annotated[
    HTTPAuthorizationCredentials | None,
    Security(
        HTTPBearer(
            scheme_name="Bearer",
            description="Вход в Swagger по логину и паролю Media Engine.",
            auto_error=False,
        )
    ),
]


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    login: LoginName
    password: Annotated[SecretStr, Field(min_length=1, max_length=256)]


class BootstrapRequest(LoginRequest):
    password: Password
    bootstrap_token: Annotated[SecretStr, Field(min_length=32, max_length=512)]
    telegram_user_id: TelegramID | None = None


class ActorCreateRequest(LoginRequest):
    password: Password
    roles: Roles
    telegram_user_id: TelegramID | None = None


class ActorUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    password: Password | SkipJsonSchema[None] = None
    roles: Roles | SkipJsonSchema[None] = Field(default=None, description=_ROLE_REPLACEMENT)
    enabled: bool | SkipJsonSchema[None] = None
    telegram_user_id: TelegramID | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> Self:
        if not self.model_fields_set or any(
            field in self.model_fields_set and getattr(self, field) is None
            for field in ("password", "roles", "enabled")
        ):
            raise ValueError("Требуются явные значения изменяемых полей")
        return self


class ActorResponse(BaseModel):
    actor_id: UUID
    login: str
    telegram_user_id: int | None
    roles: list[Role]
    enabled: bool


class SessionResponse(BaseModel):
    actor: ActorResponse
    expires_at: datetime


class BearerResponse(BaseModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_in: int


async def _read_json[T: BaseModel](request: Request, model: type[T]) -> T:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(415, "Требуется application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_JSON_BYTES:
            raise HTTPException(413, "Запрос слишком большой")
        body.extend(chunk)
    try:
        return model.model_validate_json(body, strict=True)
    except ValidationError:
        raise HTTPException(422, "Некорректный запрос") from None


async def require_api_session(
    session: AsyncSession,
    request: Request,
    bearer: HTTPAuthorizationCredentials | None,
    *,
    now: datetime,
    mutation: bool,
) -> tuple[WebSession, Principal]:
    authorization = request.headers.getlist("authorization")
    if authorization:
        active = None
        if len(authorization) == 1 and bearer is not None:
            active = await resolve_session(
                session, bearer.credentials, now=now, kind=SessionKind.BEARER
            )
        if active is None:
            raise HTTPException(
                401,
                "Недействительный или истёкший токен",
                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
        return active

    active = await resolve_session(
        session, request.cookies.get(SESSION_COOKIE), now=now, kind=SessionKind.BROWSER
    )
    if active is None:
        raise HTTPException(
            401, "Требуется действующая сессия", headers={"WWW-Authenticate": "Bearer"}
        )
    browser_session, principal = active
    if mutation and not valid_csrf(browser_session, request.headers.get(CSRF_HEADER)):
        raise HTTPException(403, "Запрос не подтверждён")
    return browser_session, principal


async def _require_administrator(
    session: AsyncSession,
    request: Request,
    bearer: HTTPAuthorizationCredentials | None,
    *,
    now: datetime,
    mutation: bool,
) -> Principal:
    _, principal = await require_api_session(session, request, bearer, now=now, mutation=mutation)
    try:
        authorize(principal, Action.MANAGE_ACTORS)
    except AuthorizationError:
        raise HTTPException(403, "Недостаточно полномочий") from None
    return principal


def _actor_response(principal: Principal, *, enabled: bool) -> ActorResponse:
    return ActorResponse(
        actor_id=principal.actor_id,
        login=principal.login,
        telegram_user_id=principal.telegram_user_id,
        roles=sorted(principal.roles),
        enabled=enabled,
    )


async def _create_actor(
    session: AsyncSession,
    *,
    login: str,
    hashed_password: str,
    roles: frozenset[Role],
    telegram_user_id: int | None,
    created_by: UUID | None,
    now: datetime,
) -> ActorResponse:
    actor_id = uuid4()
    session.add(
        Actor(
            id=actor_id,
            login=login,
            password_hash=hashed_password,
            telegram_user_id=telegram_user_id,
            enabled=True,
            created_at=now,
        )
    )
    await session.flush()
    session.add_all(ActorRole(actor_id=actor_id, role=role) for role in roles)
    record_audit(
        session,
        actor_id=created_by or actor_id,
        subject_id=actor_id,
        action="actor.created",
        now=now,
    )
    return _actor_response(Principal(actor_id, login, telegram_user_id, roles), enabled=True)


def _session_cookies(response: Response, token: str, csrf: str) -> None:
    lifetime = int(SESSION_LIFETIME.total_seconds())
    response.set_cookie(
        SESSION_COOKIE, token, max_age=lifetime, secure=True, httponly=True, samesite="strict"
    )
    response.set_cookie(CSRF_COOKIE, csrf, max_age=lifetime, secure=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"


def _request_peer(request: Request) -> str:
    return request.client.host if request.client is not None else "unknown"


def _rate_limit() -> HTTPException:
    return HTTPException(429, "Слишком много попыток", headers={"Retry-After": "60"})


@asynccontextmanager
async def _authenticated_actor(
    sessions: async_sessionmaker[AsyncSession], request: Request
) -> AsyncIterator[tuple[AsyncSession, Actor, datetime]]:
    now = utc_now()
    if not await take_authentication_slots(
        sessions, [("login/client/" + _request_peer(request), 30)], now=now
    ):
        raise _rate_limit()
    data = await _read_json(request, LoginRequest)
    name = data.login.lower()
    if not await take_authentication_slots(sessions, [("login/account/" + name, 5)], now=now):
        raise _rate_limit()
    async with sessions() as probe:
        stored_hash = await probe.scalar(
            select(Actor.password_hash).where(Actor.login == name, Actor.enabled.is_(True))
        )
    if not await verify_password(data.password, stored_hash):
        raise HTTPException(401, "Недействительные данные входа")
    async with sessions.begin() as session:
        actor = await session.scalar(
            select(Actor)
            .where(
                Actor.login == name,
                Actor.password_hash == stored_hash,
                Actor.enabled.is_(True),
            )
            .with_for_update(key_share=True)
        )
        if actor is None:
            raise HTTPException(401, "Недействительные данные входа")
        yield session, actor, utc_now()


def build_security_router(
    sessions: async_sessionmaker[AsyncSession], *, bootstrap_token: SecretStr | None = None
) -> APIRouter:
    bootstrap_bytes = (
        bootstrap_token.get_secret_value().encode("utf-8") if bootstrap_token is not None else None
    )
    if bootstrap_bytes is not None and not 32 <= len(bootstrap_bytes) <= 512:
        raise ValueError("Некорректная конфигурация токена начальной настройки")
    router = APIRouter(prefix="/api/v1/auth", tags=["authorization"])

    @router.post("/bootstrap", status_code=201, openapi_extra=json_request_body(BootstrapRequest))
    async def bootstrap(request: Request) -> ActorResponse:
        if bootstrap_bytes is None:
            raise HTTPException(404, "Начальная настройка недоступна")
        if not await take_authentication_slots(
            sessions, [("bootstrap/client/" + _request_peer(request), 5)], now=utc_now()
        ):
            raise _rate_limit()
        data = await _read_json(request, BootstrapRequest)
        supplied = data.bootstrap_token.get_secret_value().encode("utf-8")
        if not secrets.compare_digest(bootstrap_bytes, supplied):
            raise HTTPException(401, "Начальная настройка недоступна")
        # Дорогая проверка выполняется вне транзакции. Условие проверяется повторно под замком.
        async with sessions() as probe:
            if await probe.scalar(select(Actor.id).limit(1)) is not None:
                raise HTTPException(409, "Начальная настройка уже выполнена")
        password = await hash_password(data.password)
        async with sessions.begin() as session:
            await session.execute(select(func.pg_advisory_xact_lock(_ACTOR_ADMIN_LOCK)))
            if await session.scalar(select(Actor.id).limit(1)) is not None:
                raise HTTPException(409, "Начальная настройка уже выполнена")
            return await _create_actor(
                session,
                login=data.login.lower(),
                hashed_password=password,
                roles=frozenset(Role),
                telegram_user_id=data.telegram_user_id,
                created_by=None,
                now=utc_now(),
            )

    @router.post("/login", openapi_extra=json_request_body(LoginRequest))
    async def login(request: Request, response: Response) -> SessionResponse:
        async with _authenticated_actor(sessions, request) as (session, actor, now):
            token, csrf = await issue_session(
                session, actor.id, request.cookies.get(SESSION_COOKIE), now=now
            )
            record_audit(
                session, actor_id=actor.id, subject_id=actor.id, action="session.created", now=now
            )
            principal = await principal_for_actor(session, actor)
        _session_cookies(response, token, csrf)
        return SessionResponse(
            actor=_actor_response(principal, enabled=True), expires_at=now + SESSION_LIFETIME
        )

    @router.post(
        "/token",
        summary="Получить Bearer-токен",
        description=(
            "Клиенты API обменивают логин и пароль на токен сроком на 15 минут. "
            "В Swagger используется кнопка Authorize."
        ),
        openapi_extra=json_request_body(LoginRequest),
    )
    async def issue_token(request: Request, response: Response) -> BearerResponse:
        async with _authenticated_actor(sessions, request) as (session, actor, now):
            token = await issue_bearer_token(session, actor.id, now=now)
            record_audit(
                session, actor_id=actor.id, subject_id=actor.id, action="token.issued", now=now
            )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return BearerResponse(access_token=token, expires_in=int(BEARER_LIFETIME.total_seconds()))

    @router.get("/session")
    async def current_session(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> SessionResponse:
        async with sessions() as session:
            active_session, principal = await require_api_session(
                session, request, bearer, now=utc_now(), mutation=False
            )
        response.headers["Cache-Control"] = "no-store"
        return SessionResponse(
            actor=_actor_response(principal, enabled=True), expires_at=active_session.expires_at
        )

    @router.post("/logout", status_code=204)
    async def logout(request: Request, bearer: BearerCredentials) -> Response:
        now = utc_now()
        async with sessions.begin() as session:
            active_session, principal = await require_api_session(
                session, request, bearer, now=now, mutation=True
            )
            browser = active_session.kind == SessionKind.BROWSER
            if await revoke_session(session, active_session.token_digest, now=now):
                record_audit(
                    session,
                    actor_id=principal.actor_id,
                    subject_id=principal.actor_id,
                    action="session.revoked" if browser else "token.revoked",
                    now=now,
                )
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        if browser:
            response.delete_cookie(SESSION_COOKIE, secure=True, httponly=True, samesite="strict")
            response.delete_cookie(CSRF_COOKIE, secure=True, samesite="strict")
        return response

    @router.get("/actors")
    async def list_actors(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> list[ActorResponse]:
        async with sessions() as session:
            await _require_administrator(session, request, bearer, now=utc_now(), mutation=False)
            actors = await session.scalars(select(Actor).order_by(Actor.login))
            result = [
                _actor_response(await principal_for_actor(session, actor), enabled=actor.enabled)
                for actor in actors
            ]
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.post(
        "/actors",
        status_code=201,
        summary="Создать учётную запись",
        description=_ROLE_CHOICES,
        openapi_extra=json_request_body(
            ActorCreateRequest,
            examples={
                "editor": {
                    "summary": "Создать редактора",
                    "description": "Введите пароль длиной не менее 12 символов.",
                    "value": {"login": "new-editor", "password": "", "roles": [Role.EDITOR.value]},
                }
            },
        ),
    )
    async def add_actor(request: Request, bearer: BearerCredentials) -> ActorResponse:
        async with sessions() as probe:
            await _require_administrator(probe, request, bearer, now=utc_now(), mutation=True)
        data = await _read_json(request, ActorCreateRequest)
        password = await hash_password(data.password)
        try:
            async with sessions.begin() as session:
                await session.execute(select(func.pg_advisory_xact_lock(_ACTOR_ADMIN_LOCK)))
                now = utc_now()
                principal = await _require_administrator(
                    session, request, bearer, now=now, mutation=True
                )
                return await _create_actor(
                    session,
                    login=data.login.lower(),
                    hashed_password=password,
                    roles=data.roles,
                    telegram_user_id=data.telegram_user_id,
                    created_by=principal.actor_id,
                    now=now,
                )
        except IntegrityError:
            raise HTTPException(409, "Логин или идентификатор Telegram уже используется") from None

    @router.patch(
        "/actors/{actor_id}",
        summary="Изменить учётную запись",
        description=_ROLE_REPLACEMENT + "\n\n" + _ROLE_CHOICES,
        openapi_extra=json_request_body(
            ActorUpdateRequest,
            examples={
                "editor": {
                    "summary": "Назначить редактора",
                    "value": {"roles": [Role.EDITOR.value]},
                },
                "administrator-editor": {
                    "summary": "Совместить роли администратора и редактора",
                    "value": {"roles": [Role.ADMINISTRATOR.value, Role.EDITOR.value]},
                },
                "author": {
                    "summary": "Назначить автора",
                    "value": {"roles": [Role.AUTHOR.value]},
                },
            },
        ),
    )
    async def update_actor(
        actor_id: str, request: Request, bearer: BearerCredentials
    ) -> ActorResponse:
        try:
            subject_id = UUID(actor_id)
        except ValueError:
            raise HTTPException(422, "Некорректный идентификатор актора") from None
        async with sessions() as probe:
            await _require_administrator(probe, request, bearer, now=utc_now(), mutation=True)
        data = await _read_json(request, ActorUpdateRequest)
        password = await hash_password(data.password) if data.password is not None else None
        try:
            async with sessions.begin() as session:
                await session.execute(select(func.pg_advisory_xact_lock(_ACTOR_ADMIN_LOCK)))
                now = utc_now()
                principal = await _require_administrator(
                    session, request, bearer, now=now, mutation=True
                )
                subject = await session.scalar(
                    select(Actor).where(Actor.id == subject_id).with_for_update(key_share=True)
                )
                if subject is None:
                    raise HTTPException(404, "Актор не найден")
                before = await principal_for_actor(session, subject)
                roles = data.roles if data.roles is not None else before.roles
                if (
                    subject.enabled
                    and Role.ADMINISTRATOR in before.roles
                    and (data.enabled is False or Role.ADMINISTRATOR not in roles)
                ):
                    another = await session.scalar(
                        select(ActorRole.actor_id)
                        .join(Actor)
                        .where(
                            ActorRole.role == Role.ADMINISTRATOR,
                            ActorRole.actor_id != subject_id,
                            Actor.enabled.is_(True),
                        )
                        .limit(1)
                    )
                    if another is None:
                        raise HTTPException(409, "Требуется действующий администратор")
                if roles != before.roles:
                    await session.execute(delete(ActorRole).where(ActorRole.actor_id == subject_id))
                    session.add_all(ActorRole(actor_id=subject_id, role=role) for role in roles)
                if data.enabled is not None:
                    subject.enabled = data.enabled
                if "telegram_user_id" in data.model_fields_set:
                    subject.telegram_user_id = data.telegram_user_id
                if (
                    not subject.enabled
                    or Role.EDITOR not in roles
                    or "telegram_user_id" in data.model_fields_set
                ):
                    await session.execute(
                        delete(TelegramInvitation).where(TelegramInvitation.actor_id == subject_id)
                    )
                if password is not None:
                    subject.password_hash = password
                if password is not None or not subject.enabled:
                    await revoke_actor_sessions(session, subject_id, now=now)
                record_audit(
                    session,
                    actor_id=principal.actor_id,
                    subject_id=subject_id,
                    action="actor.updated",
                    now=now,
                )
                return _actor_response(
                    Principal(subject_id, subject.login, subject.telegram_user_id, roles),
                    enabled=subject.enabled,
                )
        except IntegrityError:
            raise HTTPException(409, "Идентификатор Telegram уже используется") from None

    return router
