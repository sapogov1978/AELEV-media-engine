from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, Language
from aelev_media_engine.editorial.review import current_translation_approval
from aelev_media_engine.editorial.service import (
    DraftConflict,
    _current_revision,
    check_external_freshness,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.sources.editorial import get_editorial_source_for_model
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)

if TYPE_CHECKING:
    from aelev_media_engine.editorial.translation_jobs import TranslationJob


@dataclass(frozen=True, slots=True)
class TranslationInput:
    source_language: Language
    target_language: Language
    text: str = field(repr=False)
    author_id: UUID = field(repr=False)


async def translation_input(
    session: AsyncSession, job: TranslationJob, *, lock: bool = False
) -> TranslationInput | None:
    """Закрепить действующую пару ревизий в транзакции вызывающего кода."""
    approval_id = job.approval_id
    if approval_id is None:
        return None

    reference = (
        await session.execute(select(Draft.source_revision_id).where(Draft.id == job.draft_id))
    ).one_or_none()
    if reference is None:
        return None

    source_revision_id = reference[0]
    source = credential_expires_at = None
    if source_revision_id is not None:
        # Связанные операции блокируют источник и учётную запись перед черновиком.
        try:
            source, credential_expires_at = await get_editorial_source_for_model(
                session, source_revision_id
            )
        except (SourceConflict, SourceNotFound, SourcePermissionDenied):
            return None

    draft = await session.get(
        Draft, job.draft_id, with_for_update={"read": not lock}, populate_existing=True
    )
    if (
        draft is None
        or draft.source_revision_id != source_revision_id
        or draft.language == job.target_language
        or not await current_translation_approval(session, draft, approval_id)
    ):
        return None

    original = await _current_revision(session, draft.id, draft.language)
    if original is None or original.id != job.original_revision_id:
        return None

    target = await _current_revision(session, draft.id, job.target_language)
    target_id = target.id if target is not None else None
    if target_id != job.expected_target_revision_id or (
        target is not None and target.original_revision_id == original.id
    ):
        return None

    now = utc_now()
    try:
        check_external_freshness(draft.kind, draft.published_at, now)
    except DraftConflict:
        return None
    if source is not None and (
        source.kind.value != draft.kind.value
        or (source.expires_at is not None and source.expires_at <= now)
        or (credential_expires_at is not None and credential_expires_at <= now)
    ):
        return None

    return TranslationInput(draft.language, job.target_language, original.text, original.author_id)
