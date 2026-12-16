from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.forward_model_policy import (
    ForwardSourcePolicy,
    draft_forwarded_source_policy,
)
from aelev_media_engine.editorial.material_policy import release_languages
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.review import current_translation_approval
from aelev_media_engine.editorial.service import (
    _current_revision,
    external_expires_at,
)
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import ExternalPublicationPlan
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
    source_policy: ForwardSourcePolicy
    kind: MaterialKind
    expires_at: datetime | None
    title: str | None = field(default=None, repr=False)

    def expired_at(self, now: datetime) -> bool:
        return self.expires_at is not None and self.expires_at <= now


async def translation_input(
    session: AsyncSession, job: TranslationJob, *, lock: bool = False
) -> TranslationInput | None:
    """Закрепить действующую пару ревизий в транзакции вызывающего кода."""
    approval_id = job.approval_id
    if approval_id is None:
        return None

    reference = (
        await session.execute(
            select(
                Draft.source_revision_id, Draft.request_id, Draft.source_url, Draft.article_url
            ).where(Draft.id == job.draft_id)
        )
    ).one_or_none()
    if reference is None:
        return None

    source_revision_id, request_id, source_url, article_url = reference
    access = None
    if source_revision_id is None:
        source_policy = await draft_forwarded_source_policy(
            session, request_id=request_id, source_url=source_url, article_url=article_url
        )
        if source_policy is None:
            return None
    else:
        # Связанные операции блокируют источник и учётную запись перед черновиком.
        try:
            access = await get_editorial_source_for_model(
                session, source_revision_id, draft_id=job.draft_id
            )
        except (SourceConflict, SourceNotFound, SourcePermissionDenied):
            return None
        source_policy = ((access.source.id, access.policy_version),)

    draft = await session.get(
        Draft, job.draft_id, with_for_update={"read": not lock}, populate_existing=True
    )
    if (
        draft is None
        or draft.deleted_at is not None
        or draft.archived_at is not None
        or draft.source_revision_id != source_revision_id
        or draft.request_id != request_id
        or draft.source_url != source_url
        or draft.article_url != article_url
        or draft.language == job.target_language
        or job.target_language not in release_languages(draft)
        or not await current_translation_approval(session, draft, approval_id)
    ):
        return None

    if draft.kind is MaterialKind.OWN:
        from aelev_media_engine.publication.own_release import own_translation_allowed

        if job.own_release_token is None or not await own_translation_allowed(
            session, draft, approval_id, job.own_release_token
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
    plan = await session.get(ExternalPublicationPlan, draft.id, populate_existing=True)
    if (
        plan is not None
        and approval_id != source_revision_id
        and (
            plan.original_review_id != approval_id
            or plan.slot_until is None
            or plan.slot_until <= utc_now()
        )
    ):
        return None
    deadlines = [
        external_expires_at(
            draft.kind, draft.published_at, requeued_at=plan.requeued_at if plan else None
        )
    ]
    if access is not None:
        deadlines.extend((access.source.expires_at, access.credential_expires_at))
    source = TranslationInput(
        draft.language,
        job.target_language,
        original.text,
        original.author_id,
        source_policy,
        draft.kind,
        min((deadline for deadline in deadlines if deadline is not None), default=None),
        title=original.title,
    )
    return None if source.expired_at(utc_now()) else source
