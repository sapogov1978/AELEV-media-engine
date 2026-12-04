import hmac
import json
from collections.abc import Mapping
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.inbound import InboundSettings, WebhookCallback, _auth_header, _read_body
from aelev_media_engine.inbound_adapters.viber.webhook import resolve_viber_webhook_token
from aelev_media_engine.inbound_models import InboundProvider
from aelev_media_engine.security.credentials import (
    CredentialConfigurationError,
    CredentialUnavailable,
)
from aelev_media_engine.worker import Clock


def register_inbound(
    router: APIRouter,
    sessions: async_sessionmaker[AsyncSession],
    settings: InboundSettings,
    *,
    clock: Clock,
    callbacks: Mapping[InboundProvider, WebhookCallback],
) -> None:
    @router.post(
        "/webhooks/viber/{credential_id:uuid}",
        tags=["webhooks"],
        summary="Подтвердить доступность webhook Viber",
    )
    async def viber(credential_id: UUID, request: Request) -> Response:
        signature = _auth_header(request, "X-Viber-Content-Signature")
        body = await _read_body(request, min(settings.webhook_max_bytes, 16_384))
        try:
            async with sessions() as session:
                token = await resolve_viber_webhook_token(session, credential_id)
        except CredentialUnavailable:
            raise HTTPException(401, "Подлинность запроса не подтверждена") from None
        except (CredentialConfigurationError, SQLAlchemyError):
            raise HTTPException(503, "Входящий маршрут Viber недоступен") from None
        expected = hmac.digest(token.get_secret_value().encode(), body, "sha256").hex()
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise HTTPException(401, "Подлинность запроса не подтверждена")
        try:
            data = json.loads(body)
        except ValueError:
            raise HTTPException(400, "Некорректное событие Viber") from None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("event"), str)
            or not data["event"]
        ):
            raise HTTPException(400, "Некорректное событие Viber")
        # Подтверждение доступности не меняет статус публикации.
        return Response(status_code=200)
