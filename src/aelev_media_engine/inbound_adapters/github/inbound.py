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
    _single_header,
    _store_event,
    _uuid_header,
    _verify_hmac,
    _webhook_response,
)
from aelev_media_engine.inbound_adapters.github.source_events import observe_github_webhook
from aelev_media_engine.inbound_models import InboundProvider
from aelev_media_engine.worker import Clock

INBOUND_ENVIRONMENT = {
    "github_webhook_secret": "AELEV_MEDIA_GITHUB_WEBHOOK_SECRET",
}
_GITHUB_EVENT = re.compile(r"[a-z][a-z0-9_]{0,63}")


def register_inbound(
    router: APIRouter,
    sessions: async_sessionmaker[AsyncSession],
    settings: InboundSettings,
    *,
    clock: Clock,
    callbacks: Mapping[InboundProvider, WebhookCallback],
) -> None:
    @router.post(
        "/webhooks/github",
        tags=["webhooks"],
        status_code=202,
        responses={200: {"model": WebhookResponse}},
    )
    async def github(request: Request, response: Response) -> WebhookResponse:
        secret = _configured_secret(settings.adapter_secret("github_webhook_secret"))
        signature = _auth_header(request, "X-Hub-Signature-256")
        body = await _read_body(request, settings.webhook_max_bytes)
        _verify_hmac(secret, signature, body)

        delivery = _uuid_header(request, "X-GitHub-Delivery")
        event_name = _single_header(request, "X-GitHub-Event")
        if delivery is None or event_name is None or not _GITHUB_EVENT.fullmatch(event_name):
            raise HTTPException(400, "Некорректные заголовки доставки GitHub")

        accepted = await _store_event(
            sessions,
            "github",
            delivery,
            event_name,
            body,
            clock(),
            callbacks.get("github", observe_github_webhook),
        )
        return _webhook_response(accepted, response)
