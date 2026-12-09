"""Запросы к официальному Telegram Bot API для подключения и выпуска."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.adapters.telegram.transport import (
    TELEGRAM_BOT_ORIGIN as TELEGRAM_BOT_ORIGIN,
)
from aelev_media_engine.adapters.telegram.transport import TelegramMethod as TelegramMethod
from aelev_media_engine.adapters.telegram.transport import (
    TelegramPhoto,
    request_telegram_bot,
)
from aelev_media_engine.publication.control_transport import ControlRejection, DeliveryRefused
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import CredentialReference, ExternalRequestError

_REJECTIONS: dict[int, ControlRejection] = {
    400: "invalid_post",
    401: "authentication",
    403: "permission",
    429: "rate_limited",
}


async def call_telegram_bot(
    method: TelegramMethod,
    parameters: Mapping[str, object],
    *,
    scope: CredentialScope,
    credential: CredentialReference | None = None,
    vault: CredentialVault | None = None,
    sessions: async_sessionmaker[AsyncSession] | None = None,
    setup_token: SecretStr | None = None,
    attempt_id: UUID | None = None,
    photo: TelegramPhoto | None = None,
    report_refusal: bool = False,
) -> dict[str, object] | None:
    try:
        content = json.dumps(dict(parameters), ensure_ascii=False, allow_nan=False).encode("utf-8")
        response = await request_telegram_bot(
            method,
            content,
            scope=scope,
            credential_ref=credential,
            vault=vault,
            credential_sessions=sessions,
            setup_token=setup_token,
            attempt_id=attempt_id,
            photo=photo,
            report_refusal=report_refusal,
        )
        decoded = json.loads(response.body)
        if isinstance(decoded, dict) and decoded.get("ok") is False and report_refusal:
            code = decoded.get("error_code")
            if type(code) is int and code in _REJECTIONS and response.status_code in (200, code):
                reason = _REJECTIONS[code]
                retry_at = None
                parameters_out = decoded.get("parameters")
                if reason == "rate_limited" and isinstance(parameters_out, dict):
                    seconds = parameters_out.get("retry_after")
                    if type(seconds) is int and 0 < seconds <= 2**31 - 1:
                        retry_at = datetime.now(UTC) + timedelta(seconds=seconds)
                raise DeliveryRefused(reason, retry_at)
        if not 200 <= response.status_code < 300:
            return None
    except (ExternalRequestError, SQLAlchemyError, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(decoded, dict) or decoded.get("ok") is not True:
        return None
    result = decoded.get("result")
    return cast(dict[str, object], result) if isinstance(result, dict) else None
