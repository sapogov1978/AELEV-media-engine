import hmac
import json
import re
from collections.abc import Mapping

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.inbound import (
    InboundSettings,
    WebhookCallback,
    WebhookResponse,
    _auth_header,
    _configured_secret,
    _read_body,
    _store_event,
    _webhook_response,
)
from aelev_media_engine.inbound_adapters.telegram.source_events import import_telegram_webhook
from aelev_media_engine.inbound_models import InboundProvider
from aelev_media_engine.worker import Clock

INBOUND_ENVIRONMENT = {
    "telegram_webhook_secret": "AELEV_MEDIA_TELEGRAM_WEBHOOK_SECRET",
}
_TELEGRAM_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,256}")


def validate_inbound_settings(settings: InboundSettings) -> None:
    value = settings.adapter_secret("telegram_webhook_secret")
    if (
        value
        and value.get_secret_value()
        and not _TELEGRAM_TOKEN.fullmatch(value.get_secret_value())
    ):
        raise ValueError("Недопустимый формат секрета вебхука Telegram")


def _telegram_update_id(body: bytes) -> str:
    try:
        update = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HTTPException(400, "Некорректное событие Telegram") from None

    update_id = update.get("update_id") if isinstance(update, dict) else None
    if type(update_id) is not int or not 1 <= update_id <= 2**63 - 1:
        raise HTTPException(400, "Некорректный идентификатор события Telegram")
    return str(update_id)


def register_inbound(
    router: APIRouter,
    sessions: async_sessionmaker[AsyncSession],
    settings: InboundSettings,
    *,
    clock: Clock,
    callbacks: Mapping[InboundProvider, WebhookCallback],
) -> None:
    @router.post(
        "/webhooks/telegram",
        tags=["webhooks"],
        status_code=202,
        responses={200: {"model": WebhookResponse}},
    )
    async def telegram(request: Request, response: Response) -> WebhookResponse:
        secret = _configured_secret(settings.adapter_secret("telegram_webhook_secret"))
        supplied = _auth_header(request, "X-Telegram-Bot-Api-Secret-Token")
        if not hmac.compare_digest(supplied.encode("utf-8"), secret):
            raise HTTPException(401, "Подлинность запроса не подтверждена")

        body = await _read_body(request, settings.webhook_max_bytes)
        update_id = _telegram_update_id(body)
        accepted = await _store_event(
            sessions,
            "telegram",
            update_id,
            "update",
            body,
            clock(),
            callbacks.get("telegram", import_telegram_webhook),
        )
        return _webhook_response(accepted, response)
