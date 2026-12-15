import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from html import escape
from typing import Annotated, Literal, Self
from urllib.parse import parse_qsl
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response, Security
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    AfterValidator,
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
from aelev_media_engine.security.account_email import normalize_email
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
    token_digest,
    valid_csrf,
    verify_password,
)

_MAX_JSON_BYTES = 16 * 1024
# Один замок для инициализации и проверок, сохраняющих действующего администратора.
_ACTOR_ADMIN_LOCK = 0x4145_4C45_564D_4544
_SETUP_PREFIX = "password-setup-1"
_SETUP_LIFETIME = timedelta(minutes=15)
_SETUP_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

_ROLE_DESCRIPTIONS = {
    Role.OPERATOR: "обрабатывает входящие материалы и передаёт черновики редактору",
    Role.EDITOR: "выполняет работу оператора, пишет свои посты и управляет выпуском",
    Role.ADMINISTRATOR: "выполняет все операции и управляет пользователями и настройками",
}
_ROLE_CHOICES = "**Роли Media Engine**\n\n" + "\n".join(
    f"- `{role.value}` — {_ROLE_DESCRIPTIONS[role]}." for role in Role
)
_ROLE_REPLACEMENT = (
    "Переданный массив `roles` заменяет весь набор ролей пользователя. "
    "Чтобы сохранить роли, опустите поле. В редакции должен остаться действующий администратор."
)

type LoginName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")]
type Password = Annotated[SecretStr, Field(min_length=12, max_length=256)]
type TelegramID = Annotated[int, Field(gt=0, le=MAX_TELEGRAM_USER_ID)]


def normalize_telegram_username(value: object) -> str | None:
    if isinstance(value, str):
        name = value.strip().removeprefix("@")
        if re.fullmatch(r"[A-Za-z0-9_]{1,32}", name):
            return name.lower()
    return None


def _validate_telegram_username(value: str) -> str:
    name = normalize_telegram_username(value)
    if name is None:
        raise ValueError("Укажите имя пользователя Telegram в формате @username")
    return name


type TelegramUsername = Annotated[
    str, StringConstraints(max_length=33), AfterValidator(_validate_telegram_username)
]
type Email = Annotated[str, StringConstraints(max_length=254), AfterValidator(normalize_email)]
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


class PasswordSetupRequest(LoginRequest):
    password: Password
    setup_code: Annotated[SecretStr, Field(min_length=43, max_length=43)]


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
    email: Email | None = None
    telegram_username: TelegramUsername | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> Self:
        if not self.model_fields_set or any(
            field in self.model_fields_set and getattr(self, field) is None
            for field in ("password", "roles", "enabled")
        ):
            raise ValueError("Требуются явные значения изменяемых полей")
        return self


class ActorAccess(BaseModel):
    telegram_id: str | None
    created_at: datetime
    self_account: bool
    browsers: int
    tokens: int
    invitation_until: datetime | None


class ActorResponse(BaseModel):
    actor_id: UUID
    login: str
    telegram_user_id: int | None
    roles: list[Role]
    enabled: bool
    email: str | None = None
    telegram_username: str | None = None
    password_pending: bool = False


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


def password_pending(hashed_password: str) -> bool:
    return not hashed_password or hashed_password.startswith(_SETUP_PREFIX + "$")


def _actor_response(principal: Principal, *, account: Actor) -> ActorResponse:
    return ActorResponse(
        actor_id=principal.actor_id,
        login=principal.login,
        telegram_user_id=principal.telegram_user_id,
        roles=sorted(principal.roles),
        enabled=account.enabled,
        email=account.email,
        telegram_username=account.telegram_username,
        password_pending=password_pending(account.password_hash),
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
    email: str | None = None,
    telegram_username: str | None = None,
) -> ActorResponse:
    actor_id = uuid4()
    account = Actor(
        id=actor_id,
        login=login,
        email=email,
        password_hash=hashed_password,
        telegram_user_id=telegram_user_id,
        telegram_username=telegram_username,
        enabled=True,
        created_at=now,
    )
    session.add(account)
    await session.flush()
    session.add_all(ActorRole(actor_id=actor_id, role=role) for role in roles)
    record_audit(
        session,
        actor_id=created_by or actor_id,
        subject_id=actor_id,
        action="actor.created",
        now=now,
    )
    return _actor_response(Principal(actor_id, login, telegram_user_id, roles), account=account)


async def lock_actor_administration(session: AsyncSession) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(_ACTOR_ADMIN_LOCK)))


async def read_actor_accounts(
    session: AsyncSession, principal: Principal, *, offset: int = 0, limit: int | None = None
) -> list[ActorResponse]:
    authorize(principal, Action.MANAGE_ACTORS)
    actors = await session.scalars(select(Actor).order_by(Actor.login).offset(offset).limit(limit))
    return [
        _actor_response(await principal_for_actor(session, actor), account=actor)
        for actor in actors
    ]


async def current_administrator(
    session: AsyncSession, principal: Principal, *, telegram: bool = False
) -> Principal:
    account = await session.get(Actor, principal.actor_id, populate_existing=True)
    if account is None or not account.enabled:
        raise AuthorizationError("Недостаточно полномочий")
    result = await principal_for_actor(session, account)
    if telegram and (
        result.telegram_user_id is None or result.telegram_user_id != principal.telegram_user_id
    ):
        raise AuthorizationError("Подключите Telegram к сервису")
    authorize(result, Action.MANAGE_ACTORS)
    return result


async def create_actor_account(
    session: AsyncSession,
    principal: Principal,
    *,
    login: str,
    hashed_password: str,
    roles: frozenset[Role],
    telegram_user_id: int | None = None,
    email: str | None = None,
    telegram_username: str | None = None,
    now: datetime,
) -> ActorResponse:
    authorize(principal, Action.MANAGE_ACTORS)
    return await _create_actor(
        session,
        login=login.lower(),
        hashed_password=hashed_password,
        roles=roles,
        telegram_user_id=telegram_user_id,
        created_by=principal.actor_id,
        now=now,
        email=email,
        telegram_username=telegram_username,
    )


async def update_actor_account(
    session: AsyncSession,
    principal: Principal,
    subject: Actor,
    data: ActorUpdateRequest,
    *,
    hashed_password: str | None,
    now: datetime,
) -> ActorResponse:
    authorize(principal, Action.MANAGE_ACTORS)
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
                ActorRole.actor_id != subject.id,
                Actor.enabled.is_(True),
                Actor.password_hash != "",
                ~Actor.password_hash.startswith(_SETUP_PREFIX + "$"),
            )
            .limit(1)
        )
        if another is None:
            raise HTTPException(409, "Требуется действующий администратор")
    if roles != before.roles:
        await session.execute(delete(ActorRole).where(ActorRole.actor_id == subject.id))
        session.add_all(ActorRole(actor_id=subject.id, role=role) for role in roles)
    if data.enabled is not None:
        subject.enabled = data.enabled
    if "email" in data.model_fields_set and subject.email != data.email:
        subject.email = data.email
        if password_pending(subject.password_hash):
            subject.password_hash = ""
    if (not subject.enabled or roles != before.roles) and password_pending(subject.password_hash):
        subject.password_hash = ""
    telegram_name_changed = (
        "telegram_username" in data.model_fields_set
        and data.telegram_username != subject.telegram_username
    )
    if telegram_name_changed and subject.telegram_user_id is not None:
        raise HTTPException(409, "Сначала отвяжите текущий аккаунт Telegram")
    if (
        "telegram_user_id" in data.model_fields_set
        or telegram_name_changed
        or not subject.enabled
        or roles != before.roles
    ):
        await session.execute(
            delete(TelegramInvitation).where(TelegramInvitation.actor_id == subject.id)
        )
    if "telegram_user_id" in data.model_fields_set:
        if (
            subject.telegram_user_id is not None
            and subject.telegram_user_id != data.telegram_user_id
        ):
            await revoke_actor_sessions(session, subject.id, now=now, telegram_only=True)
        subject.telegram_user_id = data.telegram_user_id
        subject.telegram_username = None
    if telegram_name_changed:
        subject.telegram_username = data.telegram_username
    if hashed_password is not None:
        subject.password_hash = hashed_password
    if hashed_password is not None or not subject.enabled:
        await revoke_actor_sessions(session, subject.id, now=now)
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=subject.id,
        action="actor.updated",
        now=now,
    )
    return _actor_response(
        Principal(subject.id, subject.login, subject.telegram_user_id, roles),
        account=subject,
    )


def password_setup_code(
    now: datetime, *, lifetime: timedelta = _SETUP_LIFETIME
) -> tuple[SecretStr, str]:
    """Выдать одноразовый код для установки пароля."""
    code = secrets.token_urlsafe(32)
    digest = token_digest(code)
    assert digest is not None
    expires = int((now + lifetime).timestamp())
    return SecretStr(code), f"{_SETUP_PREFIX}${expires}${digest.hex()}"


def _valid_setup_code(stored: str | None, code: SecretStr, now: datetime) -> bool:
    if stored is None:
        return False
    try:
        prefix, expiry, digest = stored.split("$")
        supplied = token_digest(code.get_secret_value())
        return (
            prefix == _SETUP_PREFIX
            and int(expiry) > now.timestamp()
            and supplied is not None
            and secrets.compare_digest(digest, supplied.hex())
        )
    except ValueError:
        return False


async def _set_password_from_code(
    sessions: async_sessionmaker[AsyncSession], request: Request, data: PasswordSetupRequest
) -> None:
    now = utc_now()
    login = data.login.lower()
    scopes = [
        ("password-setup/client/" + _request_peer(request), 20),
        ("password-setup/account/" + login, 5),
    ]
    if not await take_authentication_slots(sessions, scopes, now=now):
        raise _rate_limit()
    query = select(Actor).where(Actor.login == login, Actor.enabled.is_(True))
    async with sessions() as probe:
        account = await probe.scalar(query)
        stored = account.password_hash if account is not None else None
    if not _valid_setup_code(stored, data.setup_code, now):
        raise HTTPException(401, "Код для смены пароля недействителен или просрочен")
    password = await hash_password(data.password)
    async with sessions.begin() as session:
        account = await session.scalar(query.with_for_update())
        now = utc_now()
        if account is None or not _valid_setup_code(account.password_hash, data.setup_code, now):
            raise HTTPException(401, "Код для смены пароля недействителен или просрочен")
        account.password_hash = password
        await revoke_actor_sessions(session, account.id, now=now)
        record_audit(
            session,
            actor_id=account.id,
            subject_id=account.id,
            action="actor.password_set",
            now=now,
        )


_SETUP_FORM = """<form id="password-setup" method="post"
action="/api/v1/auth/password-setup" class="stack">
<label>Логин <input name="login" required autocomplete="username" maxlength="64"></label>
<label>Одноразовый код
<input name="setup_code" required autocomplete="one-time-code" minlength="43" maxlength="43">
</label>
<label>Новый пароль
<input name="password" required type="password" autocomplete="new-password"
minlength="12" maxlength="256"></label>
<button type="submit" class="primary">Установить пароль</button>
</form><script src="/manage/assets/password-setup.js" defer></script>"""


def _password_setup_page(message: str, *, done: bool = False, status: int = 200) -> HTMLResponse:
    content = '<a href="/manage/login">Войти</a>' if done else _SETUP_FORM
    return HTMLResponse(
        f'<!doctype html><html lang="ru"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<link rel="stylesheet" href="/manage/assets/manage.css">'
        '<title>Установка пароля</title><main class="login">'
        '<div class="brand">AELEV Media Engine</div><section class="card stack">'
        f"<h1>Установка пароля</h1><p>{escape(message)}</p>{content}</section></main></html>",
        status_code=status,
        headers=_SETUP_HEADERS,
    )


async def _read_setup_form(request: Request) -> PasswordSetupRequest:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_JSON_BYTES:
            raise HTTPException(413, "Запрос слишком большой")
        body.extend(chunk)
    try:
        fields = parse_qsl(body.decode(), strict_parsing=True, max_num_fields=3)
        return PasswordSetupRequest.model_validate(dict(fields))
    except ValueError:
        raise HTTPException(422, "Проверьте логин, код и длину пароля") from None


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
            await lock_actor_administration(session)
            if await session.scalar(select(Actor.id).limit(1)) is not None:
                raise HTTPException(409, "Начальная настройка уже выполнена")
            return await _create_actor(
                session,
                login=data.login.lower(),
                hashed_password=password,
                roles=frozenset({Role.ADMINISTRATOR}),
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
            actor=_actor_response(principal, account=actor), expires_at=now + SESSION_LIFETIME
        )

    @router.get("/password-setup", response_class=HTMLResponse, include_in_schema=False)
    async def password_setup_form() -> HTMLResponse:
        return _password_setup_page("Введите данные из приглашения и выберите пароль.")

    @router.post(
        "/password-setup",
        status_code=204,
        summary="Установить пароль по одноразовому коду",
        openapi_extra=json_request_body(PasswordSetupRequest),
    )
    async def setup_password(request: Request) -> Response:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type == "application/x-www-form-urlencoded":
            try:
                await _set_password_from_code(sessions, request, await _read_setup_form(request))
            except HTTPException as error:
                answer = _password_setup_page(str(error.detail), status=error.status_code)
                answer.headers.update(error.headers or {})
                return answer
            return _password_setup_page("Пароль установлен.", done=True)
        await _set_password_from_code(
            sessions, request, await _read_json(request, PasswordSetupRequest)
        )
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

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
            actor = await session.get(Actor, principal.actor_id)
            assert actor is not None
        response.headers["Cache-Control"] = "no-store"
        return SessionResponse(
            actor=_actor_response(principal, account=actor), expires_at=active_session.expires_at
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

    @router.get(
        "/actors/{actor_id:uuid}/access", summary="Проверить сеансы и приглашение пользователя"
    )
    async def actor_access(
        actor_id: UUID, request: Request, response: Response, bearer: BearerCredentials
    ) -> ActorAccess:
        response.headers["Cache-Control"] = "no-store"
        now = utc_now()
        async with sessions() as session:
            principal = await _require_administrator(
                session, request, bearer, now=now, mutation=False
            )
            account = await session.get(Actor, actor_id)
            if account is None:
                raise HTTPException(404, "Пользователь не найден")
            invitation = await session.get(TelegramInvitation, actor_id)
            browsers, tokens = (
                await session.execute(
                    select(
                        func.count().filter(WebSession.kind == SessionKind.BROWSER),
                        func.count().filter(WebSession.kind == SessionKind.BEARER),
                    ).where(
                        WebSession.actor_id == actor_id,
                        WebSession.expires_at > now,
                        WebSession.revoked_at.is_(None),
                    )
                )
            ).one()
            return ActorAccess(
                telegram_id=str(account.telegram_user_id)
                if account.telegram_user_id is not None
                else None,
                created_at=account.created_at,
                self_account=principal.actor_id == actor_id,
                browsers=browsers,
                tokens=tokens,
                invitation_until=invitation.expires_at
                if invitation and invitation.expires_at > now
                else None,
            )

    @router.delete(
        "/actors/{actor_id:uuid}/sessions",
        summary="Завершить сеансы пользователя и отозвать токены входа",
        status_code=204,
    )
    async def end_sessions(actor_id: UUID, request: Request, bearer: BearerCredentials) -> Response:
        async with sessions.begin() as session:
            await lock_actor_administration(session)
            now = utc_now()
            principal = await _require_administrator(
                session, request, bearer, now=now, mutation=True
            )
            account = await session.get(Actor, actor_id, with_for_update=True)
            if account is None:
                raise HTTPException(404, "Пользователь не найден")
            await revoke_actor_sessions(session, actor_id, now=now)
            record_audit(
                session,
                actor_id=principal.actor_id,
                subject_id=actor_id,
                action="actor.sessions_revoked",
                now=now,
            )
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.get("/actors")
    async def list_actors(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> list[ActorResponse]:
        async with sessions() as session:
            admin = await _require_administrator(
                session, request, bearer, now=utc_now(), mutation=False
            )
            result = await read_actor_accounts(session, admin)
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
                await lock_actor_administration(session)
                now = utc_now()
                principal = await _require_administrator(
                    session, request, bearer, now=now, mutation=True
                )
                return await create_actor_account(
                    session,
                    principal,
                    login=data.login,
                    hashed_password=password,
                    roles=data.roles,
                    telegram_user_id=data.telegram_user_id,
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
                "operator": {
                    "summary": "Назначить оператора",
                    "value": {"roles": [Role.OPERATOR.value]},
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
                await lock_actor_administration(session)
                now = utc_now()
                principal = await _require_administrator(
                    session, request, bearer, now=now, mutation=True
                )
                subject = await session.scalar(
                    select(Actor).where(Actor.id == subject_id).with_for_update(key_share=True)
                )
                if subject is None:
                    raise HTTPException(404, "Актор не найден")
                return await update_actor_account(
                    session, principal, subject, data, hashed_password=password, now=now
                )
        except IntegrityError:
            raise HTTPException(409, "Email или аккаунт Telegram уже используется") from None

    return router
