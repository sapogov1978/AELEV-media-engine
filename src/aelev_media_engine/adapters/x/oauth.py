import base64
import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable
from datetime import timedelta
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import Field, SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.account_fields import BrowserAuthorization
from aelev_media_engine.adapters.x.account import (
    _credential,
    normalize_destination,
    record_authorized_access,
    request_token,
)
from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import Platform, PublicationAccountBinding
from aelev_media_engine.publication.registry import (
    PlatformAccountUnavailable,
    PlatformNotFound,
    PublicationConflict,
    update_platform,
)
from aelev_media_engine.publication.schemas import DestinationInput, Input, PlatformUpdate
from aelev_media_engine.security.access import Action, Principal, permits
from aelev_media_engine.security.api import require_api_session
from aelev_media_engine.security.credentials import (
    CredentialConfigurationError,
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.security.models import Credential
from aelev_media_engine.security.sessions import CSRF_COOKIE, CSRF_HEADER

AUTHORIZE_URL = "https://x.com/i/oauth2/authorize"
START_PATH = "/channels/x/oauth/start"
_FINISH_PATH = "/channels/x/oauth/finish"
CALLBACK_PATH = "/api/v1/channels/x/oauth/callback"
_TEXT_SCOPES = "users.read tweet.read tweet.write offline.access"
_SCOPES = _TEXT_SCOPES + " media.write"
_CHANGED = "Настройки площадки изменились. Откройте их снова и повторите подключение."
_INVALID = "Срок подключения истёк или сессия изменилась. Начните подключение заново."
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


class Start(Input):
    platform_id: UUID
    expected_version: int = Field(ge=1)
    language: Language | None = None
    client_id: str = Field(min_length=1, max_length=4096)
    client_secret: SecretStr | None = Field(default=None, max_length=4096)


class Finish(Input):
    state: UUID
    code: SecretStr | None = Field(default=None, min_length=1, max_length=4096)


class Pending(Input):
    platform_id: UUID
    expected_version: int
    language: Language | None
    profile: str
    previous_binding_version: int
    verifier: str = Field(repr=False)
    client_id: str
    client_secret: str | None = Field(repr=False)
    redirect_uri: str


async def _editor(session: AsyncSession, request: Request) -> tuple[CredentialScope, Principal]:
    current, principal = await require_api_session(
        session, request, None, now=utc_now(), mutation=True
    )
    if not permits(principal, Action.MANAGE_DESTINATIONS):
        raise HTTPException(403, "Недостаточно полномочий")
    return CredentialScope.for_hashed_account(
        "x", current.token_digest.hex(), "oauth_pending"
    ), principal


def _origin(request: Request) -> str:
    origin = request.headers.get("origin")
    public = BrowserAuthorization.public_origin() or f"https://{request.url.netloc}"
    if not public.startswith("https://") or origin != public:
        raise HTTPException(400, "Откройте настройки площадки по HTTPS и повторите подключение.")
    return public


async def _target(
    session: AsyncSession,
    platform_id: UUID,
    version: int,
    language: Language | None,
    *,
    lock: bool = False,
) -> tuple[Platform, str, int]:
    query = select(Platform).where(Platform.id == platform_id)
    if lock:
        await read_language_settings(session, lock=True)
        query = query.with_for_update()
    platform = await session.scalar(query)
    if platform is None or platform.deleted_at is not None:
        raise HTTPException(404, "Площадка не найдена.")
    if platform.adapter_key != "x" or platform.edit_version != version:
        raise HTTPException(409, _CHANGED)
    if (platform.credential_mode == "shared") != (language is None):
        raise HTTPException(409, _CHANGED)
    targets = [
        d
        for d in platform.destinations
        if d.enabled and (language is None or d.language == language)
    ]
    if not targets or not all(d.url and normalize_destination(d.url) == d.url for d in targets):
        raise HTTPException(422, "Сохраните адрес профиля X и включите языковое назначение.")
    if len(targets) != 1:
        raise HTTPException(
            422, "У каждого профиля X свой доступ. Выберите отдельный доступ для каждого языка."
        )
    target = targets[0]
    assert target.url is not None
    previous = await session.scalar(
        select(PublicationAccountBinding.version)
        .where(PublicationAccountBinding.destination_id == target.id)
        .order_by(PublicationAccountBinding.version.desc())
        .limit(1)
    )
    return platform, target.url, previous or 0


async def _exchange(data: Pending, code: SecretStr) -> tuple[dict[str, SecretStr], str, int]:
    secret = SecretStr(data.client_secret) if data.client_secret else None
    result = await request_token(
        data.client_id,
        secret,
        {
            "grant_type": "authorization_code",
            "code": _credential(code.get_secret_value()),
            "code_verifier": data.verifier,
            "redirect_uri": data.redirect_uri,
        },
    )
    if result.status_code in {400, 401, 403}:
        raise HTTPException(
            422, "X отклонил подключение. Проверьте Client ID, Client Secret и адрес возврата."
        )
    if result.status_code != 200:
        raise ExternalRequestError("unsupported_response")
    try:
        response = json.loads(result.body)
        if response["token_type"].lower() != "bearer" or not set(_TEXT_SCOPES.split()) <= set(
            response["scope"].split()
        ):
            raise ValueError
        fields = {
            "client_id": SecretStr(data.client_id),
            "access_token": SecretStr(_credential(response["access_token"])),
            "refresh_token": SecretStr(_credential(response["refresh_token"])),
        }
        fields["client_secret"] = secret or SecretStr("")
        lifetime = response["expires_in"]
        if type(lifetime) is not int or lifetime <= 0:
            raise ValueError
        return fields, response["scope"], int(utc_now().timestamp()) + lifetime
    except (KeyError, TypeError, AttributeError, ValueError):
        raise HTTPException(
            422, "X не выдал необходимые права или токен обновления. Повторите подключение."
        ) from None


def build_account_router(
    sessions: async_sessionmaker[AsyncSession], refresh: Callable[[], Awaitable[None]]
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["channels"])

    @router.post(START_PATH, summary="Подключить профиль X", openapi_extra=json_request_body(Start))
    async def start(request: Request, response: Response) -> dict[str, str]:
        redirect_uri = _origin(request) + CALLBACK_PATH
        data = await read_json_request(
            request, Start, invalid_detail="Проверьте параметры подключения X."
        )
        verifier = secrets.token_urlsafe(48)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode()
        )
        try:
            async with sessions.begin() as session:
                scope, principal = await _editor(session, request)
                _, profile, previous = await _target(
                    session, data.platform_id, data.expected_version, data.language
                )
                pending = Pending(
                    platform_id=data.platform_id,
                    expected_version=data.expected_version,
                    language=data.language,
                    profile=profile,
                    previous_binding_version=previous,
                    verifier=verifier,
                    client_id=_credential(data.client_id),
                    redirect_uri=redirect_uri,
                    client_secret=_credential(data.client_secret.get_secret_value())
                    if data.client_secret
                    else None,
                )
                now = utc_now()
                await session.execute(
                    update(Credential)
                    .where(
                        Credential.provider == "x",
                        Credential.operation == "oauth_pending",
                        Credential.revoked_at.is_(None),
                        Credential.expires_at <= now,
                    )
                    .values(nonce=None, ciphertext=None, revoked_at=now, updated_at=now)
                )
                state = await CredentialVault.from_environment().store(
                    session,
                    scope,
                    SecretStr(pending.model_dump_json()),
                    actor_id=principal.actor_id,
                    expires_at=now + timedelta(minutes=10),
                )
        except CredentialConfigurationError:
            raise HTTPException(503, "Хранилище данных доступа недоступно.") from None
        except ValueError:
            raise HTTPException(422, "Проверьте Client ID и Client Secret.") from None
        response.headers.update(_HEADERS)
        return {
            "authorization_url": AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": data.client_id,
                    "redirect_uri": redirect_uri,
                    "scope": _SCOPES,
                    "state": str(state),
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                }
            )
        }

    @router.get("/channels/x/oauth/callback", response_class=HTMLResponse, include_in_schema=False)
    async def callback(request: Request) -> HTMLResponse:
        # Uvicorn builds the access-log line from this scope when the response starts.
        request.scope["query_string"] = b""
        # The subsequent same-origin POST can use the panel's SameSite=Strict session.
        html = f"""<!DOCTYPE html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Подключение X</title><link rel="stylesheet" href="/manage/assets/manage.css">
<body data-csrf-cookie="{CSRF_COOKIE}" data-csrf-header="{CSRF_HEADER}"
 data-finish="{_FINISH_PATH}">
<main><h1>Подключение X</h1><p id="result" role="status">Проверяем доступ к профилю…</p>
<a href="/manage/settings/platforms">Вернуться к площадкам</a></main>
<script type="module" src="/manage/assets/oauth-return.js"></script></body></html>"""
        return HTMLResponse(
            html,
            headers={
                **_HEADERS,
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'self'; style-src 'self'; "
                    "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
                ),
            },
        )

    @router.post(
        _FINISH_PATH,
        status_code=204,
        summary="Завершить подключение профиля X",
        openapi_extra=json_request_body(Finish),
    )
    async def finish(request: Request) -> Response:
        data = await read_json_request(request, Finish, invalid_detail="Повторите подключение X.")
        _origin(request)
        try:
            vault = CredentialVault.from_environment()
            async with sessions.begin() as session:
                scope, principal = await _editor(session, request)
                await vault._read(session, data.state, scope, lock=True)
                saved = await vault.resolve(session, data.state, scope)
                pending = Pending.model_validate_json(saved.get_secret_value())
                await vault.revoke(session, data.state, scope, actor_id=principal.actor_id)
            if data.code is None:
                return Response(status_code=204, headers=_HEADERS)
            async with sessions.begin() as session:
                _, principal = await _editor(session, request)
                platform, profile, previous = await _target(
                    session,
                    pending.platform_id,
                    pending.expected_version,
                    pending.language,
                    lock=True,
                )
                if profile != pending.profile or previous != pending.previous_binding_version:
                    raise HTTPException(409, _CHANGED)
                fields, scopes, valid_until = await _exchange(pending, data.code)
                update = PlatformUpdate(
                    name=platform.name,
                    enabled=platform.enabled,
                    adapter="x",
                    credential_mode=platform.credential_mode,
                    expected_version=platform.edit_version,
                    credentials=fields if pending.language is None else None,
                    destinations=tuple(
                        DestinationInput(
                            language=d.language,
                            url=d.url,
                            enabled=d.enabled,
                            credentials=fields if d.language == pending.language else None,
                        )
                        for d in platform.destinations
                    ),
                )
                await update_platform(session, principal, platform.id, update)
                await record_authorized_access(
                    session,
                    vault,
                    fields,
                    scopes=scopes,
                    valid_until=valid_until,
                    actor_id=principal.actor_id,
                )
        except CredentialUnavailable:
            raise HTTPException(409, _INVALID) from None
        except PublicationConflict:
            raise HTTPException(409, _CHANGED) from None
        except CredentialConfigurationError:
            raise HTTPException(503, "Хранилище данных доступа недоступно.") from None
        except ValueError:
            raise HTTPException(
                422, "Проверьте, что в X вы выбрали профиль, указанный в настройках площадки."
            ) from None
        except PlatformNotFound:
            raise HTTPException(404, "Площадка не найдена.") from None
        except (PlatformAccountUnavailable, ExternalRequestError):
            raise HTTPException(
                503, "Не удалось проверить доступ к X. Начните подключение заново."
            ) from None
        await refresh()
        return Response(status_code=204, headers=_HEADERS)

    return router
