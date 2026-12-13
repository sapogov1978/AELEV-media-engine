import json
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
from aelev_media_engine.adapters.threads import transport
from aelev_media_engine.adapters.threads.account import long_lived_token, normalize_destination
from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.language_settings import read_language_settings
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import Platform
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

AUTHORIZE_URL = "https://threads.com/oauth/authorize"
START_PATH = "/channels/threads/oauth/start"
FINISH_PATH = "/channels/threads/oauth/finish"
CALLBACK_PATH = "/api/v1/channels/threads/oauth/callback"
_SCOPES = "threads_basic,threads_content_publish,threads_manage_insights"
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_CHANGED = "Настройки площадки изменились. Откройте их и начните подключение заново."


class Start(Input):
    platform_id: UUID
    expected_version: int = Field(ge=1)
    language: Language | None = None
    client_id: str = Field(pattern=r"^[0-9]{1,24}$")
    client_secret: SecretStr = Field(min_length=1, max_length=4096)


class Pending(Start):
    redirect_uri: str
    destination_url: str


class Finish(Input):
    state: UUID
    code: SecretStr | None = Field(default=None, max_length=4096)


async def _editor(session: AsyncSession, request: Request) -> tuple[CredentialScope, Principal]:
    current, principal = await require_api_session(
        session, request, None, now=utc_now(), mutation=True
    )
    if not permits(principal, Action.MANAGE_DESTINATIONS):
        raise HTTPException(403, "Недостаточно полномочий")
    return CredentialScope.for_hashed_account(
        "threads", current.token_digest.hex(), "oauth_pending"
    ), principal


def _origin(request: Request) -> str:
    origin = BrowserAuthorization.public_origin() or f"https://{request.url.netloc}"
    if not origin.startswith("https://") or request.headers.get("origin") != origin:
        raise HTTPException(400, "Откройте настройки площадки по HTTPS")
    return origin


async def _target(
    session: AsyncSession, data: Start, *, lock: bool = False
) -> tuple[Platform, str]:
    query = select(Platform).where(Platform.id == data.platform_id)
    if lock:
        await read_language_settings(session, lock=True)
        query = query.with_for_update()
    platform = await session.scalar(query)
    if platform is None or platform.deleted_at is not None:
        raise HTTPException(404, "Площадка не найдена")
    if (
        platform.adapter_key != "threads"
        or platform.edit_version != data.expected_version
        or (platform.credential_mode == "shared") != (data.language is None)
    ):
        raise HTTPException(409, _CHANGED)
    urls = {
        item.url
        for item in platform.destinations
        if item.enabled and (data.language is None or item.language == data.language)
    }
    if len(urls) != 1:
        raise HTTPException(422, "Для разных профилей Threads выберите отдельный доступ по языкам")
    url = urls.pop()
    if url is None or normalize_destination(url) != url:
        raise HTTPException(422, "Сохраните адрес профиля Threads и включите его язык")
    return platform, url


async def _exchange(pending: Pending, code: SecretStr) -> SecretStr:
    secret = transport.secret_value(pending.client_secret)
    short = await transport.request(
        "/oauth/access_token",
        form={
            "client_id": pending.client_id,
            "client_secret": secret,
            "grant_type": "authorization_code",
            "redirect_uri": pending.redirect_uri,
            "code": transport.secret_value(code),
        },
    )
    token = transport.json_object(short).get("access_token")
    if short.status_code != 200 or not isinstance(token, str):
        raise ValueError("Threads отклонил подключение")
    return long_lived_token(
        await transport.request(
            "/access_token",
            params={
                "grant_type": "th_exchange_token",
                "client_secret": secret,
                "access_token": transport.secret_value(SecretStr(token)),
            },
        )
    )


def build_account_router(
    sessions: async_sessionmaker[AsyncSession], refresh: Callable[[], Awaitable[None]]
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["channels"])

    @router.post(START_PATH, summary="Подключить Threads", openapi_extra=json_request_body(Start))
    async def start(request: Request, response: Response) -> dict[str, str]:
        redirect_uri = _origin(request) + CALLBACK_PATH
        data = await read_json_request(
            request, Start, invalid_detail="Проверьте ID и секрет приложения Threads"
        )
        try:
            transport.secret_value(data.client_secret)
            vault = CredentialVault.from_environment()
            async with sessions.begin() as session:
                scope, principal = await _editor(session, request)
                _, url = await _target(session, data)
                now = utc_now()
                await session.execute(
                    update(Credential)
                    .where(
                        Credential.provider == "threads",
                        Credential.operation == "oauth_pending",
                        Credential.revoked_at.is_(None),
                        Credential.expires_at <= now,
                    )
                    .values(nonce=None, ciphertext=None, revoked_at=now, updated_at=now)
                )
                payload = data.model_dump(mode="json", exclude={"client_secret"})
                payload.update(
                    redirect_uri=redirect_uri,
                    destination_url=url,
                    client_secret=data.client_secret.get_secret_value(),
                )
                state = await vault.store(
                    session,
                    scope,
                    SecretStr(json.dumps(payload)),
                    actor_id=principal.actor_id,
                    expires_at=now + timedelta(minutes=10),
                )
        except CredentialConfigurationError:
            raise HTTPException(503, "Хранилище данных доступа недоступно") from None
        except ValueError:
            raise HTTPException(422, "Проверьте ID и секрет приложения Threads") from None
        response.headers.update(_HEADERS)
        return {
            "authorization_url": AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "client_id": data.client_id,
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "scope": _SCOPES,
                    "state": str(state),
                }
            )
        }

    @router.get("/channels/threads/oauth/callback", include_in_schema=False)
    async def callback(request: Request) -> HTMLResponse:
        request.scope["query_string"] = b""
        return HTMLResponse(
            f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Подключение Threads</title>
<link rel="stylesheet" href="/manage/assets/manage.css">
<body data-finish="{FINISH_PATH}" data-csrf-cookie="{CSRF_COOKIE}" data-csrf-header="{CSRF_HEADER}">
<main><h1>Подключение Threads</h1><p id="result" role="status">Проверяем доступ к профилю…</p>
<a href="/manage/settings/platforms">Вернуться к площадкам</a></main>
<script type="module" src="/manage/assets/oauth-return.js"></script></body></html>""",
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
        FINISH_PATH,
        status_code=204,
        summary="Завершить подключение Threads",
        openapi_extra=json_request_body(Finish),
    )
    async def finish(request: Request) -> Response:
        data = await read_json_request(
            request, Finish, invalid_detail="Повторите подключение Threads"
        )
        origin = _origin(request)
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
            if pending.redirect_uri != origin + CALLBACK_PATH:
                raise HTTPException(409, _CHANGED)
            token = await _exchange(pending, data.code)
            async with sessions.begin() as session:
                _, principal = await _editor(session, request)
                platform, url = await _target(session, pending, lock=True)
                if url != pending.destination_url:
                    raise HTTPException(409, _CHANGED)
                credentials = {"access_token": token}
                await update_platform(
                    session,
                    principal,
                    platform.id,
                    PlatformUpdate(
                        name=platform.name,
                        enabled=platform.enabled,
                        adapter="threads",
                        credential_mode=platform.credential_mode,
                        expected_version=platform.edit_version,
                        credentials=credentials if pending.language is None else None,
                        destinations=tuple(
                            DestinationInput(
                                language=item.language,
                                url=item.url,
                                enabled=item.enabled,
                                credentials=credentials
                                if item.language == pending.language
                                else None,
                            )
                            for item in platform.destinations
                        ),
                    ),
                )
        except (CredentialUnavailable, PublicationConflict):
            raise HTTPException(
                409, "Подключение уже завершено или устарело. Начните заново"
            ) from None
        except PlatformNotFound:
            raise HTTPException(404, "Площадка не найдена") from None
        except (CredentialConfigurationError, PlatformAccountUnavailable, ExternalRequestError):
            raise HTTPException(
                503, "Не удалось проверить доступ к Threads. Начните подключение заново"
            ) from None
        except ValueError:
            raise HTTPException(
                422, "Проверьте данные приложения и выбранный профиль Threads"
            ) from None
        await refresh()
        return Response(status_code=204, headers=_HEADERS)

    return router
