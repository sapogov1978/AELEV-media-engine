import json
from collections.abc import Mapping, Set
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.citations import publication_text_with_citations
from aelev_media_engine.editorial.external_ranking import enqueue_external_ranking
from aelev_media_engine.editorial.image_api import DraftImageView, image_view
from aelev_media_engine.editorial.images import get_draft_image
from aelev_media_engine.editorial.material_policy import release_languages
from aelev_media_engine.editorial.models import Draft, Language, MaterialKind
from aelev_media_engine.editorial.review import (
    LanguageReviewState,
    ReviewSnapshot,
    decide_review,
    for_publication,
    get_review,
    set_release_languages,
)
from aelev_media_engine.editorial.review_models import ReviewDecision
from aelev_media_engine.editorial.service import (
    DraftConflict,
    _authorized_draft,
    check_external_freshness,
    external_expires_at,
    get_draft_for_change,
)
from aelev_media_engine.jobs import as_utc, utc_now
from aelev_media_engine.publication.automatic_content import (
    automatic_delivery_request,
    publication_source,
)
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
)
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.external_planning import clear_slot, reserve_urgent_external
from aelev_media_engine.publication.freshness import expired_unpublished
from aelev_media_engine.publication.models import (
    Destination,
    DevelopmentRelease,
    ExternalPublicationPlan,
    ExternalRelease,
    ManualDeliveryAttempt,
    OwnReleaseRequest,
    Platform,
    PublicationApproval,
    PublicationSchedule,
    PublicationSelection,
)
from aelev_media_engine.publication.own_release import (
    original_accepted,
    release_signature,
    request_release,
)
from aelev_media_engine.publication.registry import (
    PublicationConflict,
    active_publication_platforms,
    available_platform_names,
    has_active_destination,
    platforms_by_name,
    selected_platforms,
)
from aelev_media_engine.publication.schemas import (
    ApprovalBlock,
    ApprovalView,
    AutomaticRouteOption,
    DestinationText,
    DevelopmentChannel,
    ExternalPlanView,
    OwnReleaseView,
    PublicationPreview,
    PublicationText,
    SelectionInput,
    Target,
)
from aelev_media_engine.publication.variants import (
    Formatter,
    destination_texts,
    queue_overlong_texts,
    variant_formatters,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit
from aelev_media_engine.sources.editorial import get_editorial_source_for_publication
from aelev_media_engine.sources.service import (
    SourceConflict,
    SourceNotFound,
    SourcePermissionDenied,
    draft_source_removed,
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
    origin = (
        await session.execute(
            select(
                Draft.source_revision_id,
                DevelopmentRelease.draft_id,
                draft_source_removed().label("removed"),
            )
            .outerjoin(DevelopmentRelease, DevelopmentRelease.draft_id == Draft.id)
            .where(Draft.id == draft_id)
        )
    ).one_or_none()
    if origin is not None and origin.removed:
        return _SourcePolicy(available=False)
    # После выпуска основанием служит согласованная новость, даже если ченджлог изменился.
    if origin is None or origin.source_revision_id is None or origin.draft_id is not None:
        return _SourcePolicy(available=True)
    revision_id = origin.source_revision_id
    try:
        access = await get_editorial_source_for_publication(session, revision_id, lock=lock)
    except (SourceConflict, SourceNotFound, SourcePermissionDenied):
        return _SourcePolicy(available=False)
    return _SourcePolicy(available=True, version=access.policy_version)


def _reapproval_token(approval_id: UUID, token: str) -> str:
    # Одинаковые тексты могут получить новое согласование после отзыва доступа.
    return sha256(approval_id.bytes + token.encode()).hexdigest()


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
    variant: DestinationText | None = None,
    *,
    allow_preparation: bool = False,
    formatter: Formatter | None = None,
) -> bool:
    if route.language not in release_languages(review.draft):
        return False
    localized = review.languages[route.language]
    revision = localized.revision if localized.state is not LanguageReviewState.STALE else None
    pending = revision is None or bool(variant and variant.state in {"over_limit", "proposed"})
    if (variant and variant.state == "invalid") or (pending and not allow_preparation):
        return False
    if adapters is None:
        return True
    adapter = adapters.get(route.adapter_key)
    if adapter is None:
        return False
    title, text = None, "."
    if not pending and variant is not None:
        title, text = variant.title, variant.text
    elif not pending and revision is not None:
        title = revision.title
        text = publication_text_with_citations(
            revision.text,
            localized.report if review.include_fact_citations else None,
            origin_urls=tuple(
                url for url in (review.draft.source_url, review.draft.article_url) if url
            ),
        )
    request = automatic_delivery_request(
        review.draft,
        route,
        attempt_id=_PREVIEW_ATTEMPT_ID,
        title=title,
        text=text,
        image=image,
        source=publication_source(review.draft),
    )
    if not adapter.permits_target(request):
        return False
    if adapter.supports_content(request):
        return True
    if not allow_preparation or pending or formatter is None or variant is not None:
        return False
    # До выбора площадки у неё ещё нет записи в destination_texts.
    try:
        full = formatter(request)
    except ValueError:
        return False
    return full.used > full.maximum and adapter.supports_content(
        replace(request, title=None, text=".")
    )


async def _automatic_route_options(
    session: AsyncSession,
    adapter_keys: Set[str],
    review: ReviewSnapshot,
    image: DraftImageView | None,
    adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
    formatted: dict[UUID, DestinationText],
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
    formatters = variant_formatters(set(adapter_keys))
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
        if _supports_automatic_route(
            route,
            review,
            image,
            adapters,
            formatted.get(route.destination_id),
            allow_preparation=True,
            formatter=formatters.get(route.adapter_key),
        )
    ]


def _release_destinations(
    platform: Platform, languages: tuple[Language, ...], selected_ids: Set[str]
) -> list[Destination]:
    if not platform.enabled:
        return []
    explicit_ids = {str(destination.id) for destination in platform.destinations} & selected_ids
    return [
        destination
        for destination in platform.destinations
        if destination.enabled
        and destination.url is not None
        and destination.language in languages
        and (not explicit_ids or str(destination.id) in explicit_ids)
    ]


def _duplicates_destination_url(
    platforms: list[Platform], languages: tuple[Language, ...], selected_ids: Set[str]
) -> bool:
    urls = [
        destination.url
        for platform in platforms
        for destination in _release_destinations(platform, languages, selected_ids)
    ]
    return len(urls) != len(set(urls))


def _targets(
    platform: Platform,
    review: ReviewSnapshot,
    selected_routes: dict[str, str],
    current_routes: dict[UUID, ControlRoute],
) -> list[Target]:
    targets = []
    for destination in _release_destinations(
        platform, release_languages(review.draft), selected_routes.keys()
    ):
        url = destination.url
        assert url is not None
        language = review.languages[destination.language]
        revision = language.revision if language.state is not LanguageReviewState.STALE else None
        selected_route_id = selected_routes.get(str(destination.id))
        current_route = current_routes.get(destination.id)
        route_id = (
            UUID(selected_route_id)
            if selected_route_id is not None
            else (current_route.id if current_route is not None else None)
        )
        targets.append(
            Target(
                platform_id=platform.id,
                platform_name=platform.name,
                platform_version=platform.version,
                destination_version=(
                    platform.destination_version if platform.access_only_updates else None
                ),
                destination_id=destination.id,
                language=destination.language,
                url=url,
                revision_id=revision.id if revision is not None else None,
                report_id=language.report.id if language.report is not None else None,
                mode="automatic",
                route_id=route_id,
                route_version=current_route.version
                if current_route is not None and current_route.id == route_id
                else None,
            )
        )
    return targets


def _editorial_block(
    review: ReviewSnapshot,
    targets: list[Target],
    source: _SourcePolicy,
    requeued_at: datetime | None,
) -> ApprovalBlock | None:
    if review.draft.kind is MaterialKind.EXTERNAL and review.draft.material_language is None:
        return "material_language_required"
    if not review.release_ready or any(target.revision_id is None for target in targets):
        return "review_pending"
    try:
        check_external_freshness(
            review.draft.kind, review.draft.published_at, utc_now(), requeued_at=requeued_at
        )
    except DraftConflict:
        return "expired"
    if not source.available:
        return "source_unavailable"
    return None


def _delivery_block(
    targets: list[Target], unavailable: list[str], *, duplicate_destinations: bool
) -> ApprovalBlock | None:
    if duplicate_destinations:
        return "duplicate_destinations"
    if any(target.route_version is not None for target in targets):
        return None
    if unavailable:
        return "unavailable_platforms"
    return "automatic_route_unavailable" if targets else "choose_destinations"


def _approved_target(target: Target, saved: Target) -> Target:
    # Подключение маршрута сохраняет согласование для прежнего аккаунта.
    same_destination_version = target.destination_version is not None and (
        target.destination_version == (saved.destination_version or saved.platform_version)
    )
    keep_version = saved.mode == "automatic" and (
        saved.route_id is None or same_destination_version
    )
    return target.model_copy(
        update={
            "route_id": saved.route_id,
            "route_version": saved.route_version,
            "platform_version": saved.platform_version if keep_version else target.platform_version,
            "destination_version": saved.destination_version
            if keep_version
            else target.destination_version,
        }
    )


async def _preview(
    session: AsyncSession,
    review: ReviewSnapshot,
    source: _SourcePolicy,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> PublicationPreview:
    review = await for_publication(session, review)
    draft = review.draft
    plan = await session.get(ExternalPublicationPlan, draft.id, populate_existing=True)
    selected_languages = release_languages(draft)
    selection = await session.get(PublicationSelection, draft.id, populate_existing=True)
    platform_ids = selection.platform_ids if selection is not None else []
    selected_routes = selection.automatic_routes if selection is not None else {}
    selection_version = selection.version if selection is not None else 0
    if draft.kind is MaterialKind.DEVELOPMENT:
        platforms = await active_publication_platforms(session)
        platform_ids = [platform.id for platform in platforms]
        selected_routes = {}
    else:
        platforms = await selected_platforms(session, platform_ids)
    current_routes = await _qualified_routes(session, platforms)
    targets = [
        target
        for platform in platforms
        for target in _targets(platform, review, selected_routes, current_routes)
    ]
    development_channels = []
    if draft.kind is MaterialKind.DEVELOPMENT:
        excluded = set(draft.excluded_development_channels)
        development_channels = [
            DevelopmentChannel(
                destination_id=target.destination_id,
                platform_id=target.platform_id,
                platform_name=target.platform_name,
                language=target.language,
                included=target.destination_id not in excluded,
            )
            for target in targets
        ]
        targets = [target for target in targets if target.destination_id not in excluded]
    image = await get_draft_image(session, draft.id)
    attachment = image_view(image) if image is not None else None
    source_material = publication_source(draft)
    languages = {}
    cited_texts = {}
    include_fact_citations = review.include_fact_citations
    origin_urls = tuple(url for url in (draft.source_url, draft.article_url) if url)
    for language, item in review.languages.items():
        revision = item.revision if item.state is not LanguageReviewState.STALE else None
        text = None
        if revision is not None:
            text = publication_text_with_citations(
                revision.text,
                item.report if include_fact_citations else None,
                origin_urls=origin_urls,
            )
            if text != revision.text:
                cited_texts[language] = text
        languages[language] = PublicationText(
            title=revision.title if revision is not None else None,
            text=text,
            review_state=item.state,
            revision_id=revision.id if revision is not None else None,
            report_id=item.report.id if item.report is not None else None,
        )
    formatted = (
        await destination_texts(
            session, draft, targets, current_routes, languages, attachment, source_material
        )
        if attachment
        else []
    )
    by_destination = {item.destination_id: item for item in formatted}
    available_automatic_routes = await _automatic_route_options(
        session,
        automatic_adapter_keys,
        review,
        attachment,
        automatic_adapters,
        by_destination,
    )
    available_ids = {
        route.id
        for route in current_routes.values()
        if route.adapter_key in automatic_adapter_keys
        and _supports_automatic_route(
            route, review, attachment, automatic_adapters, by_destination.get(route.destination_id)
        )
    }
    targets = [
        target
        if target.route_version is not None and target.route_id in available_ids
        else target.model_copy(update={"route_id": None, "route_version": None})
        for target in targets
    ]
    unavailable = {
        str(platform_id) for platform_id in set(platform_ids) - {p.id for p in platforms}
    }
    unavailable.update(
        platform.name
        for platform in platforms
        if not has_active_destination(platform, selected_languages)
    )
    unavailable_names = sorted(unavailable) if draft.kind != MaterialKind.DEVELOPMENT else []
    schedule = (
        await session.get(PublicationSchedule, draft.id)
        if draft.kind is MaterialKind.EXTERNAL
        else None
    )
    requeued_at = (
        plan.requeued_at
        if plan and plan.requeued_at
        else schedule.requeued_at
        if schedule
        else None
    )
    editorial_block = _editorial_block(review, targets, source, requeued_at)
    if attachment is None and editorial_block in (None, "review_pending"):
        editorial_block = (
            "cover_required" if draft.kind is MaterialKind.DEVELOPMENT else "image_required"
        )
    expires_at = external_expires_at(draft.kind, draft.published_at, requeued_at=requeued_at)
    decision = review.decision or review.original_decision
    delivery_block = _delivery_block(
        targets,
        unavailable_names,
        duplicate_destinations=len({target.url for target in targets}) != len(targets),
    )
    if (
        draft.kind is MaterialKind.DEVELOPMENT
        and not development_channels
        and delivery_block == "choose_destinations"
    ):
        delivery_block = "automatic_route_unavailable"
    identity: tuple[object, ...] = (
        str(draft.id),
        draft.version,
        review.review_token,
        selection_version,
        [str(platform_id) for platform_id in platform_ids],
        unavailable_names,
    )
    evidence: tuple[object, ...] = ()
    if attachment is not None:
        evidence += (str(attachment.id),)
    if draft.source_revision_id is not None:
        evidence += (source.version,)
    if source_material is not None:
        evidence += (source_material.model_dump(mode="json"),)
    if draft.tags:
        evidence += (draft.tags,)

    if cited_texts:
        evidence += ({"cited_texts": cited_texts},)

    def token_for(snapshot_targets: list[Target]) -> str:
        if draft.kind is MaterialKind.DEVELOPMENT:
            # Согласование закрепляет редакционные версии для всех нынешних и будущих площадок.
            return sha256(
                json.dumps(
                    [
                        str(draft.id),
                        draft.version,
                        review.review_token,
                        str(attachment.id) if attachment else None,
                        draft.tags,
                        cited_texts,
                        source_material.model_dump(mode="json") if source_material else None,
                    ],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        snapshot = (
            *identity,
            [item.model_dump(mode="json") for item in snapshot_targets],
            *evidence,
        )
        return sha256(
            json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    latest_row = (
        await session.execute(
            select(PublicationApproval, PublicationApproval.editor_active())
            .where(PublicationApproval.draft_id == draft.id)
            .order_by(PublicationApproval.created_at.desc(), PublicationApproval.id.desc())
            .limit(1)
        )
    ).one_or_none()
    approval = None
    if latest_row is not None:
        latest, active = latest_row
        saved_targets = {
            item.destination_id: item for item in map(Target.model_validate, latest.targets)
        }
        # Текущая доступность адаптера не меняет согласование текста и аккаунта.
        # Сверяем версию маршрута отдельно при допуске конкретной отправки.
        approved_snapshot = [
            _approved_target(target, saved_targets[target.destination_id])
            if target.destination_id in saved_targets
            else target
            for target in targets
        ]
        token = token_for(approved_snapshot)
        approval = _approval_view(
            latest,
            current=editorial_block is None
            and active
            and (
                latest.preview_token in (token, _reapproval_token(latest.id, token))
                or (
                    draft.kind is MaterialKind.DEVELOPMENT
                    and review.decision is not None
                    and latest.review_id == review.decision.id
                    and latest.draft_version == draft.version
                    and latest.image_id == (attachment.id if attachment else None)
                )
            ),
        )
    external_plan = None
    if plan is not None:
        started = await session.get(ExternalRelease, draft.id) is not None
        external_plan = ExternalPlanView.model_validate(plan).model_copy(
            update={"started": started}
        )
    own_release = None
    own = draft.kind is MaterialKind.OWN and draft.archived_at is None
    accepted = own and original_accepted(review)
    states = {item.state for item in review.languages.values()}
    needs_translations = bool(states & {LanguageReviewState.MISSING, LanguageReviewState.STALE})
    own_ready = own and (
        editorial_block is None
        or (
            accepted
            and editorial_block == "review_pending"
            and needs_translations
            and not states & {LanguageReviewState.PENDING, LanguageReviewState.FAILED}
        )
    )
    if attachment is not None and accepted and review.original_decision is not None:
        request = await session.get(OwnReleaseRequest, draft.id)
        if (
            request is not None
            and request.approval_id is None
            and request.original_review_id == review.original_decision.id
            and request.signature
            == await release_signature(session, draft, request.original_review_id)
        ):
            own_release = OwnReleaseView.model_validate(request)
    ready_destinations = {
        item.destination_id: str(item.route_id) for item in available_automatic_routes
    }
    own_immediate_available = own_ready and (
        delivery_block is None
        or (
            needs_translations
            and delivery_block == "automatic_route_unavailable"
            and any(
                target.destination_id in ready_destinations
                and (
                    str(target.destination_id) not in selected_routes
                    or selected_routes[str(target.destination_id)]
                    == ready_destinations[target.destination_id]
                )
                for target in targets
            )
        )
    )
    return PublicationPreview(
        draft_id=draft.id,
        draft_version=draft.version,
        selection_version=selection_version,
        texts_ready=review.release_ready,
        include_fact_citations=include_fact_citations,
        tags=draft.tags,
        available_platform_names=await available_platform_names(session, selected_languages),
        development_channels=development_channels,
        selected_platform_names=(
            sorted({target.platform_name for target in targets})
            if draft.kind is MaterialKind.DEVELOPMENT
            else sorted(platform.name for platform in platforms if platform.deleted_at is None)
        ),
        unavailable_platform_names=unavailable_names,
        languages=languages,
        destination_texts=formatted,
        variants_allowed=(
            attachment is not None
            and source.available
            and draft.archived_at is None
            and (expires_at is None or utc_now() < expires_at)
            and decision is not None
            and decision.decision is ReviewDecision.ACCEPTED
            and any(
                d and d.confirmed_explicitly and d.decision is ReviewDecision.ACCEPTED
                for d in (review.decision, review.original_decision)
            )
            and (plan is None or plan.slot_at is not None or plan.urgent)
        ),
        release_languages=selected_languages,
        image=attachment,
        source=source_material,
        targets=targets,
        blocker=editorial_block
        if editorial_block in {"material_language_required", "image_required", "cover_required"}
        else (
            delivery_block
            if delivery_block
            in {"choose_destinations", "duplicate_destinations", "unavailable_platforms"}
            else editorial_block or delivery_block
        ),
        preview_token=token_for(targets),
        approval=approval,
        available_automatic_routes=available_automatic_routes,
        selected_automatic_routes=selected_routes,
        external_plan=external_plan,
        own_release=own_release,
        own_release_ready=own_ready,
        own_immediate_available=own_immediate_available,
    )


async def get_preview(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    lock_for_release: bool = False,
    lock_source_policy: bool = True,
    lock_draft: bool = True,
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
        await get_review(session, principal, draft_id, lock=lock_draft),
        source,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )


async def set_development_channel(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    destination_id: UUID,
    *,
    included: bool,
) -> None:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    draft = await get_draft_for_change(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)
    if draft.kind is not MaterialKind.DEVELOPMENT:
        raise PublicationConflict("Выбор канала относится к новости разработки")
    destination = await session.get(Destination, destination_id)
    if destination is None or destination.language not in release_languages(draft):
        raise PublicationConflict("Канал недоступен для этой новости")
    excluded = set(draft.excluded_development_channels)
    if included == (destination_id not in excluded):
        return
    if included:
        excluded.remove(destination_id)
    else:
        started = (
            select(AutomaticDeliveryAttempt.id)
            .where(
                AutomaticDeliveryAttempt.draft_id == draft.id,
                AutomaticDeliveryAttempt.destination_id == destination_id,
                AutomaticDeliveryAttempt.state != "absent",
            )
            .exists()
        )
        previous = (
            select(ManualDeliveryAttempt.id)
            .where(
                ManualDeliveryAttempt.draft_id == draft.id,
                ManualDeliveryAttempt.destination_id == destination_id,
                ManualDeliveryAttempt.state.in_(("started", "published")),
            )
            .exists()
        )
        if await session.scalar(select(started | previous)):
            raise PublicationConflict("Отправка в этот канал уже началась")
        excluded.add(destination_id)
    draft.excluded_development_channels = sorted(excluded)
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=draft.id,
        action="publication.channel_included" if included else "publication.channel_excluded",
        now=utc_now(),
    )
    if included:
        # Вернуть задачу, если обработчик уже пропустил ранее исключённый канал.
        from aelev_media_engine.publication.automatic_worker import enqueue_automatic_delivery

        intent = await session.scalar(
            select(AutomaticDeliveryIntent)
            .join(
                PublicationSchedule,
                PublicationSchedule.approval_id == AutomaticDeliveryIntent.approval_id,
            )
            .where(
                AutomaticDeliveryIntent.draft_id == draft.id,
                AutomaticDeliveryIntent.destination_id == destination_id,
                AutomaticDeliveryIntent.cancelled_at.is_(None),
            )
        )
        if intent is not None:
            await enqueue_automatic_delivery(
                session, intent.id, scheduled_at=None, requeued_at=utc_now()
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
    draft = await get_draft_for_change(session, principal, draft_id, Action.MANAGE_PUBLICATIONS)
    if draft.kind is MaterialKind.DEVELOPMENT:
        raise PublicationConflict("Для новости разработки выберите каналы в карточке поста")
    selection = await session.get(PublicationSelection, draft_id, populate_existing=True)
    version = selection.version if selection is not None else 0
    if data.expected_version != version:
        raise PublicationConflict("Выбор площадок изменился. Перечитайте предпросмотр.")
    if data.own_languages is not None and draft.kind is not MaterialKind.OWN:
        raise PublicationConflict("Поле own_languages доступно только для собственного поста")
    language_choice = data.release_languages or data.own_languages
    if language_choice is not None:
        await set_release_languages(
            session,
            principal,
            draft.id,
            version=language_choice.version,
            selected=language_choice.languages,
        )
    selected_languages = release_languages(draft)
    platforms = await platforms_by_name(session, data.platform_names)
    missing = data.platform_names - {platform.name for platform in platforms}
    if missing:
        raise PublicationConflict(f"Площадки не найдены в реестре: {', '.join(sorted(missing))}")
    requested = [platform.id for platform in platforms]
    current = selection.platform_ids if selection is not None else []
    current_route_ids = selection.automatic_routes if selection is not None else {}
    if any(
        not has_active_destination(platform, selected_languages) and platform.id not in current
        for platform in platforms
    ):
        raise PublicationConflict("На площадке нет активного назначения на языках выпуска")
    review = await get_review(session, principal, draft_id)
    previous = None
    if data.automatic_routes:
        previous = await _preview(
            session,
            review,
            source,
            automatic_adapter_keys=automatic_adapter_keys,
            automatic_adapters=automatic_adapters,
        )
        available = {
            option.destination_id: option.route_id for option in previous.available_automatic_routes
        }
        selected_destinations = {
            destination.id for platform in platforms for destination in platform.destinations
        }
        for destination_id, route_id in data.automatic_routes.items():
            if destination_id not in selected_destinations or (
                current_route_ids.get(str(destination_id)) != str(route_id)
                and available.get(destination_id) != route_id
            ):
                raise PublicationConflict(
                    "Выберите проверенный автоматический маршрут из предпросмотра назначения"
                )
    requested_route_ids = {
        str(destination_id): str(route_id)
        for destination_id, route_id in data.automatic_routes.items()
    }
    if _duplicates_destination_url(platforms, selected_languages, requested_route_ids.keys()):
        raise PublicationConflict("Выберите точный адрес аккаунта только на одной площадке")
    queued_approval: ApprovalView | None = None
    if requested != current or requested_route_ids != current_route_ids:
        pending = (
            await session.get(OwnReleaseRequest, draft_id)
            if draft.kind is MaterialKind.OWN
            else None
        )
        keep_release = (
            pending is not None
            and pending.approval_id is None
            and pending.signature
            == await release_signature(session, draft, pending.original_review_id)
        )
        schedule = await session.get(PublicationSchedule, draft_id)
        if schedule is not None:
            previous = previous or await _preview(
                session,
                review,
                source,
                automatic_adapter_keys=automatic_adapter_keys,
                automatic_adapters=automatic_adapters,
            )
            if (
                previous.approval is not None
                and previous.approval.current
                and previous.approval.id == schedule.approval_id
            ):
                queued_approval = previous.approval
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
        if keep_release and pending is not None:
            pending.signature = await release_signature(session, draft, pending.original_review_id)
        plan = await session.get(
            ExternalPublicationPlan, draft_id, with_for_update=True, populate_existing=True
        )
        if plan is not None and await session.get(ExternalRelease, draft_id) is None:
            if not requested:
                clear_slot(plan)
            elif plan.score is None:
                await enqueue_external_ranking(session, plan, utc_now())
    preview = await _preview(
        session,
        review,
        source,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    await queue_overlong_texts(session, preview)
    if queued_approval is None:
        return preview
    # Сам выбор сохраняет новые точные назначения для прежнего решения по текстам.
    authorize(principal, Action.APPROVE_PUBLICATION)
    updated = await _save_approval(session, principal, review, preview, scheduled_at=None)
    return preview.model_copy(update={"approval": updated})


async def approve(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    *,
    expected_preview_token: str,
    scheduled_at: datetime | None = None,
    publish_now: bool = False,
    include_fact_citations: bool | None = None,
    automatic_adapter_keys: Set[str] = frozenset(),
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> ApprovalView | OwnReleaseView:
    authorize(principal, Action.APPROVE_PUBLICATION)
    source = await _publication_source_policy(session, draft_id)
    await get_draft_for_change(session, principal, draft_id, Action.APPROVE_PUBLICATION)
    review = await get_review(session, principal, draft_id)

    async def preview_for(snapshot: ReviewSnapshot) -> PublicationPreview:
        return await _preview(
            session,
            snapshot,
            source,
            automatic_adapter_keys=automatic_adapter_keys,
            automatic_adapters=automatic_adapters,
        )

    preview = await preview_for(review)
    own = review.draft.author_approved
    matches = preview.preview_token == expected_preview_token
    pending = (
        await session.get(OwnReleaseRequest, draft_id)
        if review.draft.kind is MaterialKind.OWN
        else None
    )
    if (
        pending is not None
        and preview.image is not None
        and pending.preview_token == expected_preview_token
        and review.original_decision is not None
        and pending.original_review_id == review.original_decision.id
        and pending.signature
        == await release_signature(session, review.draft, pending.original_review_id)
    ):
        if (publish_now, scheduled_at) != (pending.publish_now, pending.scheduled_at) or (
            include_fact_citations is not None
            and pending.include_fact_citations != include_fact_citations
        ):
            raise PublicationConflict("Выпуск уже запрошен с другими параметрами")
        if pending.approval_id is None and preview.own_release is not None:
            return preview.own_release
        if (
            preview.approval
            and preview.approval.current
            and preview.approval.id == pending.approval_id
        ):
            return preview.approval
    if not matches and own and preview.approval is not None and preview.approval.current:
        # Повтор после сохранения решения проверяет тот же комплект и назначения.
        before = await preview_for(review.before_release_decision())
        matches = before.preview_token == expected_preview_token
    if not matches:
        raise PublicationConflict(
            "Тексты, источник или назначения изменились. Перечитайте предпросмотр."
        )
    schedule = (
        await session.get(PublicationSchedule, draft_id)
        if review.draft.kind is MaterialKind.EXTERNAL
        else None
    )
    plan = await session.get(ExternalPublicationPlan, draft_id, populate_existing=True)
    editorial_block = _editorial_block(
        review,
        preview.targets,
        source,
        plan.requeued_at
        if plan and plan.requeued_at
        else schedule.requeued_at
        if schedule
        else None,
    )
    if editorial_block == "source_unavailable":
        raise PublicationConflict("Источник недоступен или ограничивает пересылку")
    if editorial_block == "material_language_required":
        raise PublicationConflict("Укажите язык внешнего материала перед согласованием")
    _require_image(review.draft, preview)
    if preview.blocker == "duplicate_destinations":
        raise PublicationConflict("Выберите точный адрес аккаунта только на одной площадке")
    if preview.own_release is not None or (
        preview.own_release_ready and editorial_block == "review_pending"
    ):
        if publish_now and (scheduled_at is not None or not preview.own_immediate_available):
            raise PublicationConflict(
                "Для немедленного выпуска выберите готовое назначение без плановой даты"
            )
        if await session.get(PublicationSchedule, draft_id) is not None:
            raise PublicationConflict("Пост уже поставлен на выпуск")
        return await request_release(
            session,
            principal,
            review,
            preview,
            publish_now=publish_now,
            scheduled_at=scheduled_at,
            include_fact_citations=review.include_fact_citations
            if include_fact_citations is None
            else include_fact_citations,
            now=utc_now(),
        )
    if editorial_block is not None:
        raise PublicationConflict("Согласуйте тексты и проверьте выбранные назначения")
    if publish_now:
        if scheduled_at is not None:
            raise PublicationConflict("Выберите немедленный выпуск или время публикации")
        if preview.blocker is not None:
            raise PublicationConflict("Выберите площадку с готовым автоматическим маршрутом")
        if review.draft.kind is MaterialKind.EXTERNAL and (
            plan is None
            or not plan.urgent
            or plan.slot_until is None
            or plan.slot_until <= utc_now()
        ):
            await reserve_urgent_external(
                session, review.draft, adapter_keys=automatic_adapter_keys
            )
        current = await session.get(PublicationSchedule, draft_id)
        if (
            current is not None
            and current.scheduled_at is not None
            and current.scheduled_at > utc_now()
        ):
            raise PublicationConflict("Измените время запланированного выпуска в медиаплане")
    if own and (
        review.decision is None
        or (
            include_fact_citations is not None
            and include_fact_citations != review.include_fact_citations
        )
    ):
        review = await decide_review(
            session,
            principal,
            draft_id,
            expected_version=review.draft.version,
            expected_review_token=review.review_token,
            decision=ReviewDecision.ACCEPTED,
            include_fact_citations=include_fact_citations,
        )
        preview = await preview_for(review)
    return await _save_approval(session, principal, review, preview, scheduled_at=scheduled_at)


async def finalize_ranked_review(
    session: AsyncSession,
    principal: Principal,
    review: ReviewSnapshot,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> tuple[ApprovalView, bool] | None:
    draft = review.draft
    if draft.kind is not MaterialKind.EXTERNAL or not review.release_ready:
        return None
    plan = await session.get(ExternalPublicationPlan, draft.id, populate_existing=True)
    if plan is None:
        return None
    source = await _publication_source_policy(session, draft.id, lock=False)
    preview = await _preview(
        session,
        review,
        source,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    if (
        preview.image is None
        or not source.available
        or preview.blocker
        in {
            "duplicate_destinations",
            "material_language_required",
            "review_pending",
            "expired",
            "source_unavailable",
        }
    ):
        return None
    approval = await _save_approval(session, principal, review, preview, scheduled_at=None)
    urgent = plan.urgent and plan.slot_until is not None and plan.slot_until > utc_now()
    return approval, urgent


async def requeue_expired_post(
    session: AsyncSession,
    principal: Principal,
    draft_id: UUID,
    approval_id: UUID,
    *,
    automatic_adapter_keys: Set[str],
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None,
) -> None:
    authorize(principal, Action.APPROVE_PUBLICATION)
    source = await _publication_source_policy(session, draft_id)
    await get_draft_for_change(session, principal, draft_id, Action.APPROVE_PUBLICATION)
    now = utc_now()
    plan = await session.get(ExternalPublicationPlan, draft_id, with_for_update=True)
    if plan is not None:
        from aelev_media_engine.editorial.review import current_translation_approval

        expired = await session.scalar(
            select(Draft.id)
            .outerjoin(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
            .join(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
            .where(Draft.id == draft_id, expired_unpublished(now, ranked=True))
        )
        if (
            expired is None
            or approval_id != plan.original_review_id
            or not source.available
            or not await current_translation_approval(
                session, await session.get_one(Draft, draft_id), approval_id
            )
        ):
            raise PublicationConflict("Согласование или источник изменились. Проверьте пост.")
        plan.requeued_at = plan.queued_at = now
        clear_slot(plan)
        selection = await session.get(PublicationSelection, draft_id)
        if plan.score is None and selection is not None and selection.platform_ids:
            await enqueue_external_ranking(session, plan, now)
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=draft_id,
            action="publication.expired_requeued",
            now=now,
        )
        return
    schedule = await session.scalar(
        select(PublicationSchedule)
        .join(Draft, Draft.id == PublicationSchedule.draft_id)
        .where(
            Draft.id == draft_id,
            PublicationSchedule.approval_id == approval_id,
            expired_unpublished(now),
        )
        .execution_options(populate_existing=True)
    )
    if schedule is None:
        raise PublicationConflict("Пост уже вернулся в очередь или недоступен для возврата")
    schedule.requeued_at = now
    preview = await _preview(
        session,
        await get_review(session, principal, draft_id),
        source,
        automatic_adapter_keys=automatic_adapter_keys,
        automatic_adapters=automatic_adapters,
    )
    if (
        preview.approval is None
        or not preview.approval.current
        or preview.approval.id != approval_id
    ):
        raise PublicationConflict("Согласование или источник изменились. Проверьте пост.")
    record_audit(
        session,
        actor_id=principal.actor_id,
        subject_id=draft_id,
        action="publication.expired_requeued",
        now=now,
    )


def _require_image(draft: Draft, preview: PublicationPreview) -> None:
    if preview.image is None:
        if draft.kind is MaterialKind.DEVELOPMENT:
            raise PublicationConflict("Загрузите обложку в настройках новостей разработки")
        raise PublicationConflict("Добавьте фото перед выпуском поста")


async def _save_approval(
    session: AsyncSession,
    principal: Principal,
    review: ReviewSnapshot,
    preview: PublicationPreview,
    *,
    scheduled_at: datetime | None,
) -> ApprovalView:
    _require_image(review.draft, preview)
    assert review.decision is not None
    await queue_overlong_texts(session, preview)
    draft = review.draft
    schedule = await session.get(PublicationSchedule, draft.id)
    requested_time = as_utc(scheduled_at) if scheduled_at is not None else None
    if requested_time is not None:
        if draft.kind is not MaterialKind.OWN:
            raise PublicationConflict("Дата выпуска задаётся только для собственного поста")
        if schedule is not None and schedule.scheduled_at != requested_time:
            raise PublicationConflict("Измените время выпуска через расписание")
    if preview.approval is not None and preview.approval.current:
        approved = preview.approval
    else:
        now = utc_now()
        created_at = (
            max(now, preview.approval.created_at + timedelta(microseconds=1))
            if preview.approval is not None
            else now
        )
        approval_id = uuid4()
        token = preview.preview_token
        if preview.approval is not None and await session.scalar(
            select(PublicationApproval.id).where(
                PublicationApproval.draft_id == draft.id,
                PublicationApproval.preview_token == token,
            )
        ):
            token = _reapproval_token(approval_id, token)
        approval = PublicationApproval(
            id=approval_id,
            draft_id=draft.id,
            draft_version=draft.version,
            selection_version=preview.selection_version,
            review_id=review.decision.id,
            image_id=preview.image.id if preview.image is not None else None,
            editor_id=principal.actor_id,
            preview_token=token,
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
        approved = _approval_view(approval, current=True)
    if schedule is None:
        session.add(
            PublicationSchedule(
                draft_id=draft.id,
                approval_id=approved.id,
                scheduled_at=(requested_time or utc_now())
                if draft.kind is MaterialKind.OWN
                else None,
            )
        )
    else:
        schedule.approval_id = approved.id
    draft.editor_requested_at = None
    await session.flush()
    return approved
