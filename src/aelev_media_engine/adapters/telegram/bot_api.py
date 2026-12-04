"""Запросы к официальному Telegram Bot API для подключения и выпуска."""

import json
from collections.abc import Mapping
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
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import CredentialReference, ExternalRequestError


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
        )
        if not 200 <= response.status_code < 300:
            return None
        decoded = json.loads(response.body)
    except (ExternalRequestError, SQLAlchemyError, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(decoded, dict) or decoded.get("ok") is not True:
        return None
    result = decoded.get("result")
    return cast(dict[str, object], result) if isinstance(result, dict) else None
