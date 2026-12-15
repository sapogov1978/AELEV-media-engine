"""Подготовка переводов после команды выпуска собственного поста."""

import json
from collections.abc import Mapping, Set
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.images import get_draft_image
from aelev_media_engine.editorial.material_policy import release_languages
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.review import (
    LanguageReviewState,
    ReviewSnapshot,
    decide_review,
    get_review,
)
from aelev_media_engine.editorial.review_models import ReviewDecision
from aelev_media_engine.editorial.service import DraftConflict, current_revisions
from aelev_media_engine.editorial.translation_jobs import enqueue_translations
from aelev_media_engine.jobs import as_utc
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.models import OwnReleaseRequest, Platform, PublicationSelection
from aelev_media_engine.publication.registry import PublicationConflict
from aelev_media_engine.publication.schemas import OwnReleaseView, PublicationPreview
from aelev_media_engine.security.access import Principal


def original_accepted(review: ReviewSnapshot) -> bool:
    original = review.original_decision
    return (
        review.draft.archived_at is None
        and original is not None
        and original.confirmed_explicitly
        and original.decision is ReviewDecision.ACCEPTED
        and (review.decision is None or review.decision.decision is ReviewDecision.ACCEPTED)
    )


async def release_signature(session: AsyncSession, draft: Draft, review_id: UUID) -> str:
    """Закрепить условия выпуска. Получение заказанного перевода сохраняет эти условия."""
    image = await get_draft_image(session, draft.id)
    selection = await session.get(PublicationSelection, draft.id)
    platform_versions = []
    if selection is not None and selection.platform_ids:
        platform_versions = [
            (str(platform_id), version)
            for platform_id, version in await session.execute(
                select(Platform.id, Platform.destination_version)
                .where(Platform.id.in_(selection.platform_ids))
                .order_by(Platform.id)
            )
        ]
    revisions = await current_revisions(session, draft.id)
    original = next((item for item in revisions if item.language == draft.language), None)
    languages = release_languages(draft)
    manual_texts = sorted(
        str(item.id)
        for item in revisions
        if item.language in languages
        and item.translation_job_id is None
        and original is not None
        and item.original_revision_id == original.id
    )
    values = (
        str(review_id),
        str(original.id) if original else None,
        languages,
        manual_texts,
        str(image.id) if image else None,
        draft.tags,
        selection.version if selection else 0,
        platform_versions,
    )
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


async def own_translation_allowed(
    session: AsyncSession, draft: Draft, approval_id: UUID, token: str | None
) -> bool:
    request = await session.get(OwnReleaseRequest, draft.id, populate_existing=True)
    return (
        request is not None
        and request.approval_id is None
        and request.original_review_id == approval_id
        and request.preview_token == token
        and request.signature == await release_signature(session, draft, approval_id)
    )


async def request_release(
    session: AsyncSession,
    principal: Principal,
    review: ReviewSnapshot,
    preview: PublicationPreview,
    *,
    publish_now: bool,
    scheduled_at: datetime | None,
    include_fact_citations: bool,
    now: datetime,
) -> OwnReleaseView:
    original = review.original_decision
    revision = review.languages[review.draft.language].revision
    if original is None or revision is None or not original_accepted(review):
        raise PublicationConflict("Сначала согласуйте исходный текст")
    current = await session.get(OwnReleaseRequest, review.draft.id)
    signature = await release_signature(session, review.draft, original.id)
    scheduled_at = as_utc(scheduled_at) if scheduled_at is not None else None
    if current is not None and current.signature == signature:
        if (current.publish_now, current.scheduled_at, current.include_fact_citations) != (
            publish_now,
            scheduled_at,
            include_fact_citations,
        ):
            raise PublicationConflict("Выпуск уже запрошен с другими параметрами")
        return OwnReleaseView.model_validate(current)
    if current is None:
        current = OwnReleaseRequest(draft_id=review.draft.id)
        session.add(current)
    current.editor_id = principal.actor_id
    current.original_review_id = original.id
    current.signature = signature
    current.preview_token = preview.preview_token
    current.publish_now = publish_now
    current.scheduled_at = scheduled_at
    current.include_fact_citations = include_fact_citations
    current.checked_at = now
    current.approval_id = None
    await session.flush()
    await enqueue_translations(
        session,
        review.draft,
        revision,
        await current_revisions(session, review.draft.id),
        approval_id=original.id,
        now=now,
        own_release_token=preview.preview_token,
    )
    return OwnReleaseView.model_validate(current)


async def prepare_due_own_releases(
    session: AsyncSession,
    now: datetime,
    limit: int,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> None:
    """Передать подготовленные посты обычному планировщику под блокировкой черновика."""
    from aelev_media_engine.publication.approval import (
        _preview,
        _publication_source_policy,
        _save_approval,
    )
    from aelev_media_engine.publication.automatic_admission import _active_editor

    pending = list(
        await session.scalars(
            select(OwnReleaseRequest)
            .join(Draft, Draft.id == OwnReleaseRequest.draft_id)
            .where(OwnReleaseRequest.approval_id.is_(None))
            .order_by(OwnReleaseRequest.checked_at, OwnReleaseRequest.draft_id)
            .limit(limit)
            .with_for_update(of=Draft, skip_locked=True)
        )
    )
    for request in pending:
        request.checked_at = now
        try:
            principal = await _active_editor(session, request.editor_id)
        except PublicationConflict:
            await session.delete(request)
            continue
        review = await get_review(session, principal, request.draft_id)
        if (
            not original_accepted(review)
            or review.original_decision is None
            or review.original_decision.id != request.original_review_id
            or request.signature
            != await release_signature(session, review.draft, request.original_review_id)
        ):
            await session.delete(request)
            continue
        if any(
            item.state
            in {
                LanguageReviewState.MISSING,
                LanguageReviewState.STALE,
                LanguageReviewState.PENDING,
                LanguageReviewState.FAILED,
            }
            for item in review.languages.values()
        ):
            continue
        try:
            if (
                review.decision is None
                or review.include_fact_citations != request.include_fact_citations
            ):
                review = await decide_review(
                    session,
                    principal,
                    request.draft_id,
                    expected_version=review.draft.version,
                    expected_review_token=review.review_token,
                    decision=ReviewDecision.ACCEPTED,
                    include_fact_citations=request.include_fact_citations,
                )
        except DraftConflict:
            # Активный обзор или замечания фактчекера могут требовать решения редактора.
            continue
        source = await _publication_source_policy(session, request.draft_id)
        preview = await _preview(
            session,
            review,
            source,
            automatic_adapter_keys=automatic_adapter_keys,
            automatic_adapters=automatic_adapters,
        )
        if preview.image is None or preview.blocker == "duplicate_destinations":
            continue
        approved = await _save_approval(
            session, principal, review, preview, scheduled_at=request.scheduled_at or now
        )
        request.approval_id = approved.id
