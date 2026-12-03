from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.review import current_translation_approval
from aelev_media_engine.editorial.service import (
    _EXTERNAL_LIFETIME,
    _current_revision,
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
    source_policy: tuple[UUID, int] | None
    expires_at: datetime | None

    def expired_at(self, now: datetime) -> bool:
        return self.expires_at is not None and self.expires_at <= now


def _draft_expiry(draft: Draft) -> datetime | None:
    if draft.kind is not MaterialKind.EXTERNAL or draft.published_at is None:
        return None
    maximum = datetime.max.replace(tzinfo=UTC)
    return min(draft.published_at, maximum - _EXTERNAL_LIFETIME) + _EXTERNAL_LIFETIME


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
    access = None
    if source_revision_id is not None:
        # Связанные операции блокируют источник и учётную запись перед черновиком.
        try:
            access = await get_editorial_source_for_model(session, source_revision_id)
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

    if access is not None and access.source.kind.value != draft.kind.value:
        return None
    deadlines = [_draft_expiry(draft)]
    source_policy = None
    if access is not None:
        source_policy = (access.source.id, access.policy_version)
        deadlines.extend((access.source.expires_at, access.credential_expires_at))
    source = TranslationInput(
        draft.language,
        job.target_language,
        original.text,
        original.author_id,
        source_policy,
        min((deadline for deadline in deadlines if deadline is not None), default=None),
    )
    return None if source.expired_at(utc_now()) else source
