import hashlib
from datetime import datetime

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import enqueue
from aelev_media_engine.source_adapters.contracts import (
    SourceAdapterError,
    json_value,
    object_value,
)
from aelev_media_engine.source_adapters.github import github_changelog_push
from aelev_media_engine.source_adapters.telegram import (
    TelegramBotChannel,
    normalize_telegram_update,
    telegram_channel,
)
from aelev_media_engine.source_sync import SOURCE_REFRESH_KIND, github_changelog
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
    get_source,
    get_source_by_external_id,
    import_source_batch,
    resolve_telegram_channel,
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
    source = await resolve_telegram_channel(session, channel.chat_id, channel.username, now)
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


async def observe_github_webhook(
    session: AsyncSession, event_name: str, body: bytes, now: datetime
) -> None:
    """Приостановить приватный источник или поставить публичную сверку в очередь."""
    if event_name not in {"repository", "push"}:
        return
    try:
        payload = object_value(json_value(body))
    except SourceAdapterError:
        raise HTTPException(400, "Некорректное событие GitHub") from None
    repo = payload.get("repository")
    if not isinstance(repo, dict):
        return
    repository_id = repo.get("id")
    if type(repository_id) is not int or not 0 < repository_id < 2**63:
        return
    source = await get_source_by_external_id(session, "github", str(repository_id))
    if source is None:
        return
    source = await get_source(session, source.id, lock=True)
    if source.status != SourceStatus.ACTIVE or source.access != SourceAccess.PUBLIC:
        return
    unavailable = (
        repo.get("private") is True
        or repo.get("visibility") == "internal"
        or (event_name == "repository" and payload.get("action") in ("privatized", "deleted"))
    )
    if unavailable:
        await revoke_source_access(session, source.id, now=now)
        return
    if event_name != "push":
        return
    try:
        relevant = github_changelog_push(body, github_changelog(source.url, source.external_id))
    except SourceAdapterError:
        return
    if relevant:
        await enqueue(
            session,
            kind=SOURCE_REFRESH_KIND,
            idempotency_key=f"{source.id}:{source.policy_version}:{hashlib.sha256(body).hexdigest()}",
            payload={"source_id": str(source.id), "policy_version": source.policy_version},
            now=now,
        )
