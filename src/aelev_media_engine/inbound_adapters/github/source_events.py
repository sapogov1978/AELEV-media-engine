import hashlib
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import enqueue
from aelev_media_engine.source_adapters.contracts import (
    SourceAdapterError,
    json_value,
    object_value,
)
from aelev_media_engine.source_adapters.github.source import github_changelog_push
from aelev_media_engine.source_adapters.github.sources import github_changelog
from aelev_media_engine.source_sync import SOURCE_REFRESH_KIND
from aelev_media_engine.sources.schemas import SourceAccess, SourceStatus
from aelev_media_engine.sources.service import (
    get_source,
    get_source_by_external_id,
    revoke_source_access,
)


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
