import json
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.image_api import image_view
from aelev_media_engine.editorial.images import get_draft_image
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.review import LanguageReviewState, ReviewSnapshot, get_review
from aelev_media_engine.editorial.review_models import ReviewDecision
from aelev_media_engine.editorial.service import (
    DraftConflict,
    _authorized_draft,
    check_external_freshness,
)
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.models import (
    Platform,
    PublicationApproval,
    PublicationSelection,
)
from aelev_media_engine.publication.registry import (
    PublicationConflict,
    available_platform_names,
    has_active_destination,
    platforms_by_name,
    selected_platforms,
)
from aelev_media_engine.publication.schemas import (
    ApprovalBlock,
    ApprovalView,
    PublicationPreview,
    PublicationText,
    SelectionInput,
    Target,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit
from aelev_media_engine.sources.editorial import get_editorial_source_for_publication
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
)


@dataclass(frozen=True, slots=True)
class _SourcePolicy:
    available: bool
    version: int | None = None


async def _publication_source_policy(session: AsyncSession, draft_id: UUID) -> _SourcePolicy:
    # Источник блокируется до черновика, как при проверке и переводе текста.
    origin = (
        await session.execute(
            select(Draft.source_revision_id, Draft.attribution).where(Draft.id == draft_id)
        )
    ).one_or_none()
    if origin is None or origin.source_revision_id is None:
        return _SourcePolicy(available=True)
    try:
        access = await get_editorial_source_for_publication(session, origin.source_revision_id)
    except (SourceConflict, SourceNotFound, SourcePermissionDenied):
        return _SourcePolicy(available=False)
    available = origin.attribution != "forward" or access.source.can_forward
    return _SourcePolicy(available=available, version=access.policy_version)


def _approval_view(approval: PublicationApproval, *, current: bool) -> ApprovalView:
    return ApprovalView(
        id=approval.id,
        editor_id=approval.editor_id,
        created_at=as_utc(approval.created_at),
        review_id=approval.review_id,
        image_id=approval.image_id,
        draft_version=approval.draft_version,
        selection_version=approval.selection_version,
        targets=[Target.model_validate(target) for target in approval.targets],
        current=current,
    )


def _targets(platform: Platform, review: ReviewSnapshot) -> list[Target]:
    if not platform.enabled:
        return []
    targets = []
    for destination in platform.destinations:
        if not destination.enabled:
            continue
        language = review.languages[destination.language]
        revision = language.revision if language.state is not LanguageReviewState.STALE else None
        targets.append(
            Target(
                platform_id=platform.id,
                platform_name=platform.name,
                platform_version=platform.version,
                destination_id=destination.id,
                language=destination.language,
                url=destination.url,
                revision_id=revision.id if revision is not None else None,
                report_id=language.report.id if language.report is not None else None,
            )
        )
    return targets


def _block(
    review: ReviewSnapshot,
    targets: list[Target],
    unavailable: list[str],
    source: _SourcePolicy,
) -> ApprovalBlock | None:
    if unavailable:
        return "unavailable_platforms"
    if not targets:
        return "choose_destinations"
    if (
        review.decision is None
        or review.decision.decision is not ReviewDecision.ACCEPTED
        or any(target.revision_id is None for target in targets)
    ):
        return "review_pending"
    try:
        check_external_freshness(review.draft.kind, review.draft.published_at, utc_now())
    except DraftConflict:
        return "expired"
    if not source.available:
        return "source_unavailable"
    return None


async def _preview(
    session: AsyncSession, review: ReviewSnapshot, source: _SourcePolicy
) -> PublicationPreview:
    draft = review.draft
    selection = await session.get(PublicationSelection, draft.id)
    platform_ids = selection.platform_ids if selection is not None else []
    selection_version = selection.version if selection is not None else 0
    platforms = await selected_platforms(session, platform_ids)
    targets = [target for platform in platforms for target in _targets(platform, review)]
    unavailable = {
        str(platform_id) for platform_id in set(platform_ids) - {p.id for p in platforms}
    }
    unavailable.update(
        platform.name for platform in platforms if not has_active_destination(platform)
    )
    unavailable_names = sorted(unavailable)
    blocker = _block(review, targets, unavailable_names, source)
    image = await get_draft_image(session, draft.id)
    attachment = image_view(image) if image is not None else None
    snapshot: tuple[object, ...] = (
        str(draft.id),
        draft.version,
        review.review_token,
        selection_version,
        [str(platform_id) for platform_id in platform_ids],
        unavailable_names,
        [target.model_dump(mode="json") for target in targets],
    )
    if attachment is not None:
        snapshot += (str(attachment.id),)
    if draft.source_revision_id is not None:
        snapshot += (source.version,)
    token = sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    latest = await session.scalar(
        select(PublicationApproval)
        .where(PublicationApproval.draft_id == draft.id)
        .order_by(PublicationApproval.created_at.desc(), PublicationApproval.id.desc())
        .limit(1)
    )
    approval = (
        _approval_view(latest, current=latest.preview_token == token and blocker is None)
        if latest is not None
        else None
    )
    languages = {}
    for language, item in review.languages.items():
        revision = item.revision if item.state is not LanguageReviewState.STALE else None
        languages[language] = PublicationText(
            title=revision.title if revision is not None else None,
            text=revision.text if revision is not None else None,
            review_state=item.state,
            revision_id=revision.id if revision is not None else None,
            report_id=item.report.id if item.report is not None else None,
        )
    return PublicationPreview(
        draft_id=draft.id,
        draft_version=draft.version,
        selection_version=selection_version,
        available_platform_names=await available_platform_names(session),
        selected_platform_names=sorted(platform.name for platform in platforms),
        unavailable_platform_names=unavailable_names,
        languages=languages,
        image=attachment,
        targets=targets,
        blocker=blocker,
        preview_token=token,
        approval=approval,
    )


async def get_preview(
    session: AsyncSession, principal: Principal, draft_id: UUID, *, lock_for_release: bool = False
) -> PublicationPreview:
    authorize(principal, Action.APPROVE_PUBLICATION)
    source = await _publication_source_policy(session, draft_id)
    if lock_for_release:
        await _authorized_draft(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)
    return await _preview(session, await get_review(session, principal, draft_id), source)


async def set_selection(
    session: AsyncSession, principal: Principal, draft_id: UUID, data: SelectionInput
) -> PublicationPreview:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    source = await _publication_source_policy(session, draft_id)
    await _authorized_draft(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)
    selection = await session.get(PublicationSelection, draft_id)
    version = selection.version if selection is not None else 0
    if data.expected_version != version:
        raise PublicationConflict("Выбор площадок изменился. Перечитайте предпросмотр.")
    platforms = await platforms_by_name(session, data.platform_names)
    missing = data.platform_names - {platform.name for platform in platforms}
    if missing:
        raise PublicationConflict(f"Площадки не найдены в реестре: {', '.join(sorted(missing))}")
    requested = [platform.id for platform in platforms]
    current = selection.platform_ids if selection is not None else []
    if any(
        not has_active_destination(platform) and platform.id not in current
        for platform in platforms
    ):
        raise PublicationConflict("У новой выбранной площадки нет активных языковых назначений")
    if requested != current:
        if selection is None:
            session.add(PublicationSelection(draft_id=draft_id, version=1, platform_ids=requested))
        else:
            selection.platform_ids = requested
            selection.version += 1
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=draft_id,
            action="publication.selection_updated",
            now=utc_now(),
        )
        await session.flush()
    return await _preview(session, await get_review(session, principal, draft_id), source)


async def approve(
    session: AsyncSession, principal: Principal, draft_id: UUID, *, expected_preview_token: str
) -> ApprovalView:
    authorize(principal, Action.APPROVE_PUBLICATION)
    source = await _publication_source_policy(session, draft_id)
    await _authorized_draft(session, principal, draft_id, Action.APPROVE_PUBLICATION)
    review = await get_review(session, principal, draft_id)
    preview = await _preview(session, review, source)
    if preview.preview_token != expected_preview_token:
        raise PublicationConflict("Тексты или назначения изменились. Перечитайте предпросмотр.")
    if preview.blocker == "source_unavailable":
        raise PublicationConflict("Источник недоступен или Telegram ограничивает пересылку")
    if preview.blocker is not None or review.decision is None:
        raise PublicationConflict("Согласуйте тексты и проверьте выбранные назначения")
    if preview.approval is not None and preview.approval.current:
        return preview.approval
    now = utc_now()
    created_at = (
        max(now, preview.approval.created_at + timedelta(microseconds=1))
        if preview.approval is not None
        else now
    )
    approval = PublicationApproval(
        id=uuid4(),
        draft_id=draft_id,
        draft_version=review.draft.version,
        selection_version=preview.selection_version,
        review_id=review.decision.id,
        image_id=preview.image.id if preview.image is not None else None,
        editor_id=principal.actor_id,
        preview_token=preview.preview_token,
        targets=[target.model_dump(mode="json") for target in preview.targets],
        created_at=created_at,
    )
    session.add(approval)
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=approval.id,
        action="publication.approved",
        now=now,
    )
    await session.flush()
    return _approval_view(approval, current=True)
