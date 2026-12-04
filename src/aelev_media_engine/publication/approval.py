import json
from collections.abc import Mapping, Set
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.images import get_draft_image
from aelev_media_engine.editorial.material_policy import release_languages
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.review import LanguageReviewState, ReviewSnapshot, get_review
from aelev_media_engine.editorial.review_models import ReviewDecision
from aelev_media_engine.editorial.service import (
    DraftConflict,
    _authorized_draft,
    check_external_freshness,
)
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.automatic_content import (
    automatic_delivery_request,
    publication_source,
)
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.models import (
    Destination,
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
    AutomaticRouteOption,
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

_PREVIEW_ATTEMPT_ID = UUID(int=0)


@dataclass(frozen=True, slots=True)
class _SourcePolicy:
    available: bool
    version: int | None = None


async def _publication_source_policy(
    session: AsyncSession, draft_id: UUID, *, lock: bool = True
) -> _SourcePolicy:
    # Команды блокируют источник перед черновиком в том же порядке, что и проверка текста.
    revision_id = await session.scalar(select(Draft.source_revision_id).where(Draft.id == draft_id))
    if revision_id is None:
        return _SourcePolicy(available=True)
    try:
        access = await get_editorial_source_for_publication(session, revision_id, lock=lock)
    except (SourceConflict, SourceNotFound, SourcePermissionDenied):
        return _SourcePolicy(available=False)
    return _SourcePolicy(available=True, version=access.policy_version)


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


async def _qualified_routes(
    session: AsyncSession, platforms: list[Platform]
) -> dict[UUID, ControlRoute]:
    destinations = {
        target.id: (platform.version, target.url, target.language)
        for platform in platforms
        if platform.enabled
        for target in platform.destinations
        if target.enabled and target.url is not None
    }
    if not destinations:
        return {}
    routes = await session.scalars(
        select(ControlRoute)
        .where(ControlRoute.destination_id.in_(destinations))
        .distinct(ControlRoute.destination_id)
        .order_by(ControlRoute.destination_id, ControlRoute.version.desc())
    )
    return {
        route.destination_id: route
        for route in routes
        if route.qualified_at is not None
        and (route.platform_version, route.destination_url, route.language)
        == destinations[route.destination_id]
    }


def _supports_automatic_route(
    route: ControlRoute,
    review: ReviewSnapshot,
    image: DraftImageView | None,
    adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> bool:
    if route.language not in release_languages(review.draft):
        return False
    if adapters is None:
        return True
    adapter = adapters.get(route.adapter_key)
    localized = review.languages[route.language]
    revision = localized.revision
    if adapter is None or revision is None or localized.state is LanguageReviewState.STALE:
        return False
    request = automatic_delivery_request(
        review.draft,
        route,
        attempt_id=_PREVIEW_ATTEMPT_ID,
        title=revision.title,
        text=revision.text,
        image=image,
        source=publication_source(review.draft),
    )
    return adapter.permits_target(request) and adapter.supports_content(request)


async def _automatic_route_options(
    session: AsyncSession,
    adapter_keys: Set[str],
    review: ReviewSnapshot,
    image: DraftImageView | None,
    adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> list[AutomaticRouteOption]:
    if not adapter_keys:
        return []
    latest = (
        select(ControlRoute.id)
        .where(ControlRoute.destination_id == Destination.id)
        .order_by(ControlRoute.version.desc())
        .limit(1)
        .correlate(Destination)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Platform.name, ControlRoute)
        .select_from(Platform)
        .join(Destination, Destination.platform_id == Platform.id)
        .join(ControlRoute, ControlRoute.id == latest)
        .where(
            Platform.enabled,
            Destination.enabled,
            Destination.language.in_(release_languages(review.draft)),
            ControlRoute.qualified_at.is_not(None),
            ControlRoute.adapter_key.in_(adapter_keys),
            ControlRoute.platform_version == Platform.version,
            ControlRoute.destination_url == Destination.url,
            ControlRoute.language == Destination.language,
        )
        .order_by(Platform.name, Destination.language, Destination.id)
    )
    return [
        AutomaticRouteOption(
            destination_id=route.destination_id,
            platform_name=platform_name,
            language=route.language,
            destination_url=route.destination_url,
            route_id=route.id,
            route_version=route.version,
        )
        for platform_name, route in rows
        if _supports_automatic_route(route, review, image, adapters)
    ]


def _duplicates_destination_url(platforms: list[Platform], languages: tuple[Language, ...]) -> bool:
    urls = [
        target.url
        for platform in platforms
        if platform.enabled
        for target in platform.destinations
        if target.enabled and target.url is not None and target.language in languages
    ]
    return len(urls) != len(set(urls))


def _targets(
    platform: Platform,
    review: ReviewSnapshot,
    selected_routes: dict[str, str],
    current_routes: dict[UUID, ControlRoute],
) -> list[Target]:
    if not platform.enabled:
        return []
    selected_languages = release_languages(review.draft)
    targets = []
    for destination in platform.destinations:
        url = destination.url
        if not destination.enabled or url is None or destination.language not in selected_languages:
            continue
        language = review.languages[destination.language]
        revision = language.revision if language.state is not LanguageReviewState.STALE else None
        selected_route_id = selected_routes.get(str(destination.id))
        current_route = current_routes.get(destination.id)
        targets.append(
            Target(
                platform_id=platform.id,
                platform_name=platform.name,
                platform_version=platform.version,
                destination_id=destination.id,
                language=destination.language,
                url=url,
                revision_id=revision.id if revision is not None else None,
                report_id=language.report.id if language.report is not None else None,
                mode="automatic" if selected_route_id is not None else "manual",
                route_id=UUID(selected_route_id) if selected_route_id is not None else None,
                route_version=current_route.version
                if current_route is not None and str(current_route.id) == selected_route_id
                else None,
            )
        )
    return targets


def _block(
    review: ReviewSnapshot,
    targets: list[Target],
    unavailable: list[str],
    source: _SourcePolicy,
    *,
    stale_automatic_route: bool,
    duplicate_destinations: bool,
) -> ApprovalBlock | None:
    if review.draft.kind is MaterialKind.EXTERNAL and review.draft.material_language is None:
        return "material_language_required"
    if unavailable:
        return "unavailable_platforms"
    if not targets:
        return "choose_destinations"
    if duplicate_destinations:
        return "duplicate_destinations"
    if stale_automatic_route:
        return "automatic_route_unavailable"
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
    session: AsyncSession,
    review: ReviewSnapshot,
    source: _SourcePolicy,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> PublicationPreview:
    draft = review.draft
    selected_languages = release_languages(draft)
    selection = await session.get(PublicationSelection, draft.id)
    platform_ids = selection.platform_ids if selection is not None else []
    selected_routes = selection.automatic_routes if selection is not None else {}
    selection_version = selection.version if selection is not None else 0
    platforms = await selected_platforms(session, platform_ids)
    current_routes = await _qualified_routes(session, platforms) if selected_routes else {}
    targets = [
        target
        for platform in platforms
        for target in _targets(platform, review, selected_routes, current_routes)
    ]
    stale_automatic_route = selected_routes.keys() != {
        str(target.destination_id) for target in targets if target.route_version is not None
    }
    image = await get_draft_image(session, draft.id)
    attachment = image_view(image) if image is not None else None
    source_material = publication_source(draft)
    available_automatic_routes = await _automatic_route_options(
        session, automatic_adapter_keys, review, attachment, automatic_adapters
    )
    if automatic_adapters is not None:
        stale_automatic_route |= not set(selected_routes.values()).issubset(
            {str(option.route_id) for option in available_automatic_routes}
        )
    unavailable = {
        str(platform_id) for platform_id in set(platform_ids) - {p.id for p in platforms}
    }
    unavailable.update(
        platform.name
        for platform in platforms
        if not has_active_destination(platform, selected_languages)
    )
    unavailable_names = sorted(unavailable)
    blocker = _block(
        review,
        targets,
        unavailable_names,
        source,
        stale_automatic_route=stale_automatic_route,
        duplicate_destinations=_duplicates_destination_url(platforms, selected_languages),
    )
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
    if source_material is not None:
        snapshot += (source_material.model_dump(mode="json"),)
    if draft.tags:
        snapshot += (draft.tags,)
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
        tags=draft.tags,
        available_platform_names=await available_platform_names(session, selected_languages),
        selected_platform_names=sorted(platform.name for platform in platforms),
        unavailable_platform_names=unavailable_names,
        languages=languages,
        release_languages=selected_languages,
        image=attachment,
        source=source_material,
        targets=targets,
        blocker=blocker,
        preview_token=token,
        approval=approval,
        available_automatic_routes=available_automatic_routes,
    )


async def get_preview(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    lock_for_release: bool = False,
    lock_source_policy: bool = True,
    automatic_adapter_keys: Set[str] = frozenset(),
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> PublicationPreview:
    authorize(principal, Action.APPROVE_PUBLICATION)
    source = await _publication_source_policy(
        session, draft_id, lock=lock_for_release or lock_source_policy
    )
    if lock_for_release:
        await _authorized_draft(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)
    return await _preview(
        session,
        await get_review(session, principal, draft_id),
        source,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )


async def set_selection(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    data: SelectionInput,
    *,
    automatic_adapter_keys: Set[str] = frozenset(),
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> PublicationPreview:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    source = await _publication_source_policy(session, draft_id)
    draft = await _authorized_draft(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)
    selected_languages = release_languages(draft)
    selection = await session.get(PublicationSelection, draft_id)
    version = selection.version if selection is not None else 0
    if data.expected_version != version:
        raise PublicationConflict("Выбор площадок изменился. Перечитайте предпросмотр.")
    platforms = await platforms_by_name(session, data.platform_names)
    missing = data.platform_names - {platform.name for platform in platforms}
    if missing:
        raise PublicationConflict(f"Площадки не найдены в реестре: {', '.join(sorted(missing))}")
    if _duplicates_destination_url(platforms, selected_languages):
        raise PublicationConflict("Выберите точный адрес аккаунта только на одной площадке")
    requested = [platform.id for platform in platforms]
    current = selection.platform_ids if selection is not None else []
    current_route_ids = selection.automatic_routes if selection is not None else {}
    if any(
        not has_active_destination(platform, selected_languages) and platform.id not in current
        for platform in platforms
    ):
        raise PublicationConflict("На площадке нет активного назначения на языках выпуска")
    review = await get_review(session, principal, draft_id)
    if data.automatic_routes:
        available = await _qualified_routes(session, platforms)
        image = await get_draft_image(session, draft_id) if automatic_adapters is not None else None
        attachment = image_view(image) if image is not None else None
        for destination_id, route_id in data.automatic_routes.items():
            route = available.get(destination_id)
            if (
                route is None
                or route.id != route_id
                or route.adapter_key not in automatic_adapter_keys
                or not _supports_automatic_route(route, review, attachment, automatic_adapters)
            ):
                raise PublicationConflict(
                    "Выберите проверенный автоматический маршрут из предпросмотра назначения"
                )
    requested_route_ids = {
        str(destination_id): str(route_id)
        for destination_id, route_id in data.automatic_routes.items()
    }
    if requested != current or requested_route_ids != current_route_ids:
        if selection is None:
            session.add(
                PublicationSelection(
                    draft_id=draft_id,
                    version=1,
                    platform_ids=requested,
                    automatic_routes=requested_route_ids,
                )
            )
        else:
            selection.platform_ids = requested
            selection.automatic_routes = requested_route_ids
            selection.version += 1
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=draft_id,
            action="publication.selection_updated",
            now=utc_now(),
        )
        await session.flush()
    return await _preview(
        session,
        review,
        source,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )


async def approve(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    expected_preview_token: str,
    automatic_adapter_keys: Set[str] = frozenset(),
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> ApprovalView:
    authorize(principal, Action.APPROVE_PUBLICATION)
    source = await _publication_source_policy(session, draft_id)
    await _authorized_draft(session, principal, draft_id, Action.APPROVE_PUBLICATION)
    review = await get_review(session, principal, draft_id)
    preview = await _preview(
        session,
        review,
        source,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    if preview.preview_token != expected_preview_token:
        raise PublicationConflict(
            "Тексты, источник или назначения изменились. Перечитайте предпросмотр."
        )
    if preview.blocker == "source_unavailable":
        raise PublicationConflict("Источник недоступен или ограничивает пересылку")
    if preview.blocker == "duplicate_destinations":
        raise PublicationConflict("Выберите точный адрес аккаунта только на одной площадке")
    available_route_ids = {option.route_id for option in preview.available_automatic_routes}
    if preview.blocker == "automatic_route_unavailable" or any(
        target.route_id not in available_route_ids
        for target in preview.targets
        if target.mode == "automatic"
    ):
        raise PublicationConflict("Автоматический маршрут изменился или недоступен")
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
