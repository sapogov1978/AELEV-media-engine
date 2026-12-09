from base64 import b64decode
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, SecretStr, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.adapters.whatsapp.account import available_channels
from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import Platform
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
    PublicationConflict,
    update_platform,
)
from aelev_media_engine.publication.schemas import DestinationInput, Input, PlatformUpdate
from aelev_media_engine.security.access import Action, Principal, permits
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.security.credentials import (
    CredentialConfigurationError,
    CredentialScope,
    CredentialUnavailable,
    CredentialVault,
)
from aelev_media_engine.security.egress import ExternalRequestError
from aelev_media_engine.security.models import Credential

_EXPIRED = "Срок подключения истёк. Откройте новый QR-код."
_CHANGED = "Настройки площадки изменились. Откройте настройки снова."
_UNAVAILABLE = "Служба WhatsApp Web недоступна. Проверьте её настройки."
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


class Start(Input):
    platform_id: UUID
    expected_version: int = Field(ge=1)
    language: Language | None = None


class Poll(Start):
    attempt: UUID


class Selection(Input):
    language: Language
    url: str = Field(min_length=1, max_length=2048)


class Finish(Poll):
    destinations: list[Selection] = Field(min_length=1)


class SessionStatus(BaseModel):
    status: Literal["qr", "starting", "disconnected", "connected"]
    qr: Annotated[str, Field(max_length=524288)] | None = None


async def _context(
    session: AsyncSession,
    request: Request,
    data: Start,
    bearer: HTTPAuthorizationCredentials | None,
) -> tuple[Principal, CredentialScope, Platform]:
    user_session, principal = await require_api_session(
        session, request, bearer, now=utc_now(), mutation=True
    )
    if not permits(principal, Action.MANAGE_DESTINATIONS):
        raise HTTPException(403, "Недостаточно полномочий")
    platform = await session.get(Platform, data.platform_id)
    if platform is None:
        raise HTTPException(404, "Площадка не найдена.")
    if (
        platform.adapter_key != "whatsapp"
        or platform.version != data.expected_version
        or (data.language is None) != (platform.credential_mode == "shared")
        or (data.language and data.language not in {d.language for d in platform.destinations})
    ):
        raise HTTPException(409, _CHANGED)
    scope = CredentialScope.for_hashed_account(
        "whatsapp",
        f"{principal.actor_id}:{user_session.token_digest.hex()}:{platform.id}:{platform.version}:{data.language}",
        "web_pairing",
    )
    return principal, scope, platform


def _vault() -> CredentialVault:
    try:
        return CredentialVault.from_environment()
    except CredentialConfigurationError:
        raise HTTPException(503, "Хранилище данных доступа недоступно.") from None


async def _profile(
    session: AsyncSession, vault: CredentialVault, scope: CredentialScope, attempt: UUID
) -> SecretStr:
    try:
        return await vault.resolve(session, attempt, scope)
    except CredentialUnavailable:
        raise HTTPException(409, _EXPIRED) from None


async def _status(profile: SecretStr) -> SessionStatus:
    try:
        response = await transport.session_status(profile)
        if response.status_code != 200:
            raise HTTPException(503, _UNAVAILABLE)
        state = SessionStatus.model_validate_json(response.body)
        if state.status == "qr":
            if not state.qr or not state.qr.startswith("data:image/png;base64,"):
                raise ValueError
            if not b64decode(state.qr.split(",", 1)[1], validate=True).startswith(
                b"\x89PNG\r\n\x1a\n"
            ):
                raise ValueError
        return state
    except (ValueError, ExternalRequestError):
        raise HTTPException(503, _UNAVAILABLE) from None


def build_account_router(
    sessions: async_sessionmaker[AsyncSession], refresh: Callable[[], Awaitable[None]]
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/channels/whatsapp/pair", tags=["channels"])

    @router.post(
        "/start", summary="Начать подключение WhatsApp", openapi_extra=json_request_body(Start)
    )
    async def start(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> dict[str, object]:
        data = await read_json_request(
            request, Start, invalid_detail="Проверьте настройки площадки."
        )
        async with sessions.begin() as session:
            principal, scope, _ = await _context(session, request, data, bearer)
            try:
                transport.gateway_config()
            except ExternalRequestError:
                raise HTTPException(503, _UNAVAILABLE) from None
            # Блокировка сериализует выделение мест для неподтверждённых профилей.
            await session.execute(select(func.pg_advisory_xact_lock(827492209225)))
            now = utc_now()
            pending = (
                Credential.provider == scope.provider,
                Credential.operation == scope.operation,
                Credential.revoked_at.is_(None),
            )
            await session.execute(
                update(Credential)
                .where(*pending, Credential.expires_at <= now)
                .values(nonce=None, ciphertext=None, revoked_at=now, updated_at=now)
            )
            attempt = await session.scalar(
                select(Credential.id).where(*pending, Credential.account == scope.account)
            )
            if attempt is None:
                if (
                    await session.scalar(
                        select(func.count()).select_from(Credential).where(*pending)
                    )
                    or 0
                ) >= 16:
                    raise HTTPException(
                        429, "Слишком много незавершённых подключений. Повторите позже."
                    )
                attempt = await _vault().store(
                    session,
                    scope,
                    SecretStr(str(uuid4())),
                    actor_id=principal.actor_id,
                    expires_at=now + timedelta(minutes=10),
                )
        response.headers.update(_HEADERS)
        return {"attempt": str(attempt), "status": "starting"}

    @router.post(
        "/status",
        summary="Показать QR-код и доступные каналы",
        openapi_extra=json_request_body(Poll),
    )
    async def status(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> dict[str, object]:
        data = await read_json_request(request, Poll, invalid_detail="Откройте подключение снова.")
        async with sessions.begin() as session:
            _, scope, _ = await _context(session, request, data, bearer)
            profile = await _profile(session, _vault(), scope, data.attempt)
        state = await _status(profile)
        result: dict[str, object] = {"attempt": str(data.attempt), "status": state.status}
        if state.status == "qr":
            result["qr"] = state.qr
        if state.status == "connected":
            try:
                result["channels"] = [
                    {"name": c.name, "url": c.url} for c in await available_channels(profile)
                ]
            except (PlatformAccountUnavailable, InvalidPlatformAccount):
                raise HTTPException(
                    503, "Не удалось прочитать каналы подключённого номера."
                ) from None
        response.headers.update(_HEADERS)
        return result

    @router.post(
        "/finish", summary="Сохранить каналы WhatsApp", openapi_extra=json_request_body(Finish)
    )
    async def finish(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> dict[str, bool]:
        data = await read_json_request(request, Finish, invalid_detail="Выберите языки и каналы.")
        async with sessions.begin() as session:
            principal, scope, platform = await _context(session, request, data, bearer)
            vault = _vault()
            profile = await _profile(session, vault, scope, data.attempt)
            if (await _status(profile)).status != "connected":
                raise HTTPException(409, "Отсканируйте QR-код, затем выберите канал.")
            selections = {d.language: d.url for d in data.destinations}
            known = {d.language for d in platform.destinations}
            required = (
                {d.language for d in platform.destinations if d.enabled}
                if data.language is None
                else {data.language}
            )
            if (
                len(selections) != len(data.destinations)
                or selections.keys() - known
                or required - selections.keys()
                or (data.language is not None and selections.keys() != {data.language})
            ):
                raise HTTPException(422, "Выберите канал для каждого включённого языка.")
            credentials = {"session_id": profile}
            try:
                update_data = PlatformUpdate(
                    name=platform.name,
                    enabled=platform.enabled,
                    expected_version=data.expected_version,
                    adapter="whatsapp",
                    credential_mode=platform.credential_mode,
                    credentials=credentials if data.language is None else None,
                    destinations=tuple(
                        DestinationInput(
                            language=d.language,
                            url=selections.get(d.language, d.url),
                            enabled=True if d.language in selections else d.enabled,
                            credentials=credentials if d.language == data.language else None,
                        )
                        for d in platform.destinations
                    ),
                )
                await update_platform(
                    session, principal, data.platform_id, update_data, qr_paired=True
                )
                await vault.revoke(session, data.attempt, scope, actor_id=principal.actor_id)
                # Сохраняем ссылку в базе только после закрепления профиля браузером.
                await transport.claim(profile)
            except (InvalidPlatformAccount, ValidationError):
                raise HTTPException(
                    422, "Проверьте выбранные языки и доступ номера к каналам."
                ) from None
            except PublicationConflict:
                raise HTTPException(409, _CHANGED) from None
            except (PlatformAccountUnavailable, ExternalRequestError):
                raise HTTPException(503, _UNAVAILABLE) from None
        await refresh()
        response.headers.update(_HEADERS)
        return {"connected": True}

    return router
