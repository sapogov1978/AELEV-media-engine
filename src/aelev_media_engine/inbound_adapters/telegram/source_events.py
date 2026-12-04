from datetime import datetime

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.source_adapters.contracts import SourceAdapterError
from aelev_media_engine.source_adapters.telegram.source import (
    TelegramBotChannel,
    normalize_telegram_update,
    telegram_channel,
)
from aelev_media_engine.sources.models import SourceRevision
from aelev_media_engine.sources.schemas import (
    SourceAccess,
    SourceImportBatch,
    SourceImportEvent,
    SourceOperation,
    SourceStatus,
)
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourcePermissionDenied,
    confirm_provider_source,
    get_source,
    import_source_batch,
    revoke_source_access,
)


def _telegram_revision_order(revision: str) -> tuple[int, int] | None:
    timestamp, _, update_id = revision.partition(":")
    if (
        timestamp.isascii()
        and timestamp.isdecimal()
        and update_id.isascii()
        and update_id.isdecimal()
    ):
        return int(timestamp), int(update_id)
    return None


async def import_telegram_webhook(
    session: AsyncSession, _event_name: str, body: bytes, now: datetime
) -> None:
    """Принять обновление разрешённого канала в транзакции защищённого webhook."""
    try:
        channel = telegram_channel(body)
    except SourceAdapterError:
        raise HTTPException(400, "Некорректное событие канала Telegram") from None
    if channel is None:
        return
    username = channel.username.lower() if channel.username is not None else None
    source = await confirm_provider_source(
        session,
        "telegram",
        str(channel.chat_id),
        provisional_id=f"@{username}" if username is not None else None,
        confirmed_url=f"https://t.me/{username}" if username is not None else None,
        now=now,
    )
    if source is None:
        return
    source = await get_source(session, source.id, lock=True)
    if source.access == SourceAccess.PUBLIC and channel.username is None:
        await revoke_source_access(session, source.id, now=now)
        return
    if source.status != SourceStatus.ACTIVE or source.access not in {
        SourceAccess.PUBLIC,
        SourceAccess.AUTHORIZED,
    }:
        return

    try:
        record = normalize_telegram_update(
            body,
            TelegramBotChannel(channel.chat_id),
            include_content=SourceOperation.STORE in source.permissions,
        )
        if record is None:
            return
        previous = await session.scalar(
            select(SourceRevision.revision)
            .where(
                SourceRevision.source_id == source.id,
                SourceRevision.external_id == record.external_id,
            )
            .order_by(SourceRevision.observation_number.desc())
            .limit(1)
        )
        previous_order = _telegram_revision_order(previous) if previous else None
        new_order = _telegram_revision_order(record.revision)
        if new_order is not None and previous_order is not None and new_order < previous_order:
            return
        batch = SourceImportBatch(
            source_id=source.id,
            records=(SourceImportEvent.model_validate(record.as_event()),),
            expected_version=source.policy_version,
        )
    except (SourceAdapterError, ValidationError):
        raise HTTPException(400, "Некорректная ревизия публикации Telegram") from None

    try:
        await import_source_batch(session, batch, now=now)
    except (SourceConflict, SourcePermissionDenied):
        raise HTTPException(503, "Подключение источника изменилось во время приёма") from None
