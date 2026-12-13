import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.whatsapp import transport
from aelev_media_engine.adapters.whatsapp.account import WHATSAPP_ADAPTER_KEY, channel_code
from aelev_media_engine.adapters.whatsapp.device import store_device
from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import Platform
from aelev_media_engine.publication.registry import (
    InvalidPlatformAccount,
    PlatformAccountUnavailable,
    PlatformNotFound,
    PublicationConflict,
    update_platform,
)
from aelev_media_engine.publication.schemas import DestinationInput, Input, PlatformUpdate
from aelev_media_engine.security.access import Action, Principal, permits
from aelev_media_engine.security.api import BearerCredentials, require_api_session
from aelev_media_engine.security.credentials import CredentialConfigurationError, CredentialVault

_PREFIX = "/channels/whatsapp/pair"
START_PATH = f"{_PREFIX}/start"
STATUS_PATH = f"{_PREFIX}/status"
_ATTEMPT_SECONDS = transport.PAIRING_TIMEOUT
_ATTEMPT_LIMIT = 8
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_EXPIRED = "Срок подключения истёк. Откройте новый QR-код."
_CHANGED = "Настройки площадки изменились. Откройте площадку заново."
_UNAVAILABLE = "Не удалось подключиться к WhatsApp. Повторите позже."
_NEEDS_CHANNEL = "Сохраните ссылку на канал WhatsApp и включите языковое назначение."
_LINK_ERRORS = {
    "pairing_expired": _EXPIRED,
    "not_channel_admin": "Подключите номер с правом публикации в выбранных каналах.",
    "channel_unavailable": "Проверьте ссылки на каналы и доступ к ним с этого номера.",
    "channel_mismatch": "Проверьте ссылки на каналы в настройках площадки.",
    "rate_limited": "WhatsApp ограничил частоту запросов. Повторите позже.",
    "client_busy": "Идёт другое подключение. Повторите позже.",
}


class PairingStart(Input):
    platform_id: UUID
    expected_version: int = Field(ge=1)
    language: Language | None = None


class PairingStatus(PairingStart):
    attempt: UUID


class PairingView(BaseModel):
    attempt: UUID
    status: Literal["starting", "qr", "linked", "failed"]
    qr: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class _Owner:
    actor_id: UUID
    session_digest: bytes = field(repr=False)
    platform_id: UUID
    version: int
    language: Language | None


@dataclass(slots=True)
class _Attempt:
    owner: _Owner
    targets: tuple[str, ...]
    deadline: float
    timer: asyncio.TimerHandle
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    frame: transport.PairingFrame | None = field(default=None, repr=False)
    qr_deadline: float = 0
    error: str | None = None
    linked: bool = False


async def _owner(
    session: AsyncSession,
    request: Request,
    bearer: HTTPAuthorizationCredentials | None,
    data: PairingStart,
) -> tuple[Principal, _Owner]:
    current, principal = await require_api_session(
        session, request, bearer, now=utc_now(), mutation=True
    )
    if not permits(principal, Action.MANAGE_DESTINATIONS):
        raise HTTPException(403, "Недостаточно полномочий")
    return principal, _Owner(
        principal.actor_id,
        current.token_digest,
        data.platform_id,
        data.expected_version,
        data.language,
    )


async def _target(session: AsyncSession, owner: _Owner) -> tuple[Platform, tuple[str, ...]]:
    platform = await session.get(Platform, owner.platform_id)
    if platform is None or platform.deleted_at is not None:
        raise HTTPException(404, "Площадка не найдена.")
    if (
        platform.adapter_key != WHATSAPP_ADAPTER_KEY
        or platform.edit_version != owner.version
        or (platform.credential_mode == "shared") != (owner.language is None)
    ):
        raise HTTPException(409, _CHANGED)
    try:
        codes = (
            channel_code(destination.url)
            for destination in platform.destinations
            if destination.enabled
            and destination.url is not None
            and (owner.language is None or destination.language == owner.language)
        )
        targets = tuple(dict.fromkeys(codes))
    except ValueError:
        raise HTTPException(422, _NEEDS_CHANNEL) from None
    if not targets:
        raise HTTPException(422, _NEEDS_CHANNEL)
    return platform, targets


def _vault() -> CredentialVault:
    try:
        return CredentialVault.from_environment()
    except CredentialConfigurationError:
        raise HTTPException(503, "Хранилище данных доступа недоступно.") from None


async def _run_pairing(attempt: _Attempt) -> None:
    process = None
    try:
        async with asyncio.timeout_at(attempt.deadline):
            process = await transport.start_pairing(attempt.targets)
            while True:
                frame = await process.read()
                if frame.event == "error":
                    attempt.error = _LINK_ERRORS.get(frame.reason or "", _UNAVAILABLE)
                    attempt.frame = None
                    return
                attempt.frame = frame
                if frame.event == "linked":
                    return
                attempt.qr_deadline = asyncio.get_running_loop().time() + (frame.expires_in or 0)
    except TimeoutError:
        attempt.error = _EXPIRED
    except transport.WhatsAppClientError as error:
        attempt.error = _LINK_ERRORS.get(error.reason, _UNAVAILABLE)
    finally:
        if process is not None:
            await process.close()


async def _finish(
    session: AsyncSession, principal: Principal, platform: Platform, attempt: _Attempt
) -> None:
    frame = attempt.frame
    assert frame is not None and frame.session is not None
    language = attempt.owner.language
    try:
        reference = await store_device(
            session, _vault(), frame.session, frame.channels, principal.actor_id
        )
        credentials = {"device": SecretStr(str(reference))}
        await update_platform(
            session,
            principal,
            platform.id,
            PlatformUpdate(
                name=platform.name,
                enabled=platform.enabled,
                expected_version=attempt.owner.version,
                adapter=platform.adapter_key,
                credential_mode=platform.credential_mode,
                credentials=credentials if language is None else None,
                destinations=tuple(
                    DestinationInput(
                        language=destination.language,
                        url=destination.url,
                        enabled=destination.enabled,
                        credentials=credentials if language == destination.language else None,
                    )
                    for destination in platform.destinations
                ),
            ),
            device_linked=True,
        )
    except (PlatformNotFound, PublicationConflict):
        raise HTTPException(409, _CHANGED) from None
    except (PlatformAccountUnavailable, transport.WhatsAppClientError):
        raise HTTPException(503, _UNAVAILABLE) from None
    except (InvalidPlatformAccount, ValidationError):
        raise HTTPException(
            422, "Проверьте право номера публиковать во всех выбранных каналах."
        ) from None


def build_account_router(
    sessions: async_sessionmaker[AsyncSession], refresh: Callable[[], Awaitable[None]]
) -> APIRouter:
    attempts: dict[UUID, _Attempt] = {}
    tasks: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            running = tuple(tasks)
            for task in running:
                task.cancel()
            for attempt in attempts.values():
                attempt.timer.cancel()
            attempts.clear()
            await asyncio.gather(*running, return_exceptions=True)

    router = APIRouter(prefix="/api/v1", tags=["channels"], lifespan=lifespan)

    @router.post(
        START_PATH,
        summary="Начать подключение WhatsApp",
        openapi_extra=json_request_body(PairingStart),
    )
    async def start(request: Request, response: Response, bearer: BearerCredentials) -> PairingView:
        response.headers.update(_HEADERS)
        data = await read_json_request(
            request, PairingStart, invalid_detail="Проверьте настройки площадки."
        )
        async with sessions() as session:
            _, owner = await _owner(session, request, bearer, data)
            _, targets = await _target(session, owner)
        _vault()
        if not transport.available():
            raise HTTPException(
                503, "Клиент WhatsApp недоступен в этой установке.", headers=_HEADERS
            )
        loop = asyncio.get_running_loop()
        previous = next(
            ((key, item) for key, item in attempts.items() if item.owner == owner), None
        )
        if previous is not None:
            key, item = previous
            if item.error is None and loop.time() < item.deadline:
                return PairingView(attempt=key, status="starting")
            item.timer.cancel()
            del attempts[key]
        if len(attempts) >= _ATTEMPT_LIMIT:
            raise HTTPException(
                429, "Слишком много подключений. Повторите позже.", headers=_HEADERS
            )
        key = uuid4()
        deadline = loop.time() + _ATTEMPT_SECONDS
        timer = loop.call_at(deadline, attempts.pop, key, None)
        attempt = attempts[key] = _Attempt(owner, targets, deadline, timer)
        task = asyncio.create_task(_run_pairing(attempt))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return PairingView(attempt=key, status="starting")

    @router.post(
        STATUS_PATH,
        summary="Показать QR-код и сохранить привязку",
        openapi_extra=json_request_body(PairingStatus),
    )
    async def status(
        request: Request, response: Response, bearer: BearerCredentials
    ) -> PairingView:
        response.headers.update(_HEADERS)
        data = await read_json_request(
            request, PairingStatus, invalid_detail="Откройте подключение заново."
        )
        async with sessions() as session:
            principal, owner = await _owner(session, request, bearer, data)
            attempt = attempts.get(data.attempt)
            if attempt is None or attempt.owner != owner:
                raise HTTPException(409, _EXPIRED, headers=_HEADERS)
            async with attempt.lock:
                now = asyncio.get_running_loop().time()
                if now >= attempt.deadline or attempts.get(data.attempt) is not attempt:
                    raise HTTPException(409, _EXPIRED, headers=_HEADERS)
                if attempt.linked:
                    return PairingView(attempt=data.attempt, status="linked")
                platform, targets = await _target(session, owner)
                if targets != attempt.targets:
                    raise HTTPException(409, _CHANGED, headers=_HEADERS)
                if attempt.error is not None:
                    return PairingView(attempt=data.attempt, status="failed", message=attempt.error)
                if attempt.frame is None:
                    return PairingView(attempt=data.attempt, status="starting")
                if attempt.frame.event == "qr":
                    if now >= attempt.qr_deadline:
                        return PairingView(attempt=data.attempt, status="starting")
                    return PairingView(attempt=data.attempt, status="qr", qr=attempt.frame.qr)
                await _finish(session, principal, platform, attempt)
                await session.commit()
                attempt.frame = None
                attempt.linked = True
        await refresh()
        return PairingView(attempt=data.attempt, status="linked")

    return router
