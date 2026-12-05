from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.analytics.contracts import PublicationProof
from aelev_media_engine.analytics.models import AnalyticsPublication
from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.jobs import as_utc
from aelev_media_engine.publication.automatic_models import (
    AutomaticDeliveryAttempt,
    AutomaticDeliveryIntent,
    AutomaticDeliveryObservation,
)
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.models import PublicationApproval
from aelev_media_engine.publication.schemas import Target

_REQUEST = TypeAdapter(AutomaticDeliveryRequest)


class PublicationNotVerified(LookupError):
    pass


async def _confirmed_topic(session: AsyncSession, draft: Draft) -> str | None:
    if draft.kind is not MaterialKind.EXTERNAL or draft.source_revision_id is None:
        return None
    result = await session.execute(
        select(EditorialCandidateDecision.decision, EditorialSelection.topic)
        .join(
            EditorialSelection,
            and_(
                EditorialSelection.revision_id == EditorialCandidateDecision.revision_id,
                EditorialSelection.policy_version == EditorialCandidateDecision.policy_version,
            ),
        )
        .where(
            EditorialCandidateDecision.revision_id == draft.source_revision_id,
            EditorialCandidateDecision.decided_at <= draft.created_at,
            EditorialSelection.created_at <= draft.created_at,
        )
        .order_by(
            EditorialCandidateDecision.decided_at.desc(),
            EditorialCandidateDecision.policy_version.desc(),
        )
        .limit(1)
    )
    row = result.one_or_none()
    return row.topic if row is not None and row.decision == "accepted" else None


def _approved_target(
    approval: PublicationApproval,
    attempt: AutomaticDeliveryAttempt,
    request: AutomaticDeliveryRequest,
) -> Target:
    try:
        targets = [Target.model_validate(target) for target in approval.targets]
    except ValidationError:
        raise PublicationNotVerified("Не удалось прочитать согласованное назначение") from None
    matched = [item for item in targets if item.destination_id == attempt.destination_id]
    if len(matched) == 1:
        target = matched[0]
        if (
            target.mode == "automatic"
            and target.url == request.destination_url
            and target.language == request.language
        ):
            return target
    raise PublicationNotVerified("Попытка относится к другому назначению")


async def materialize_publication(
    session: AsyncSession, attempt_id: UUID
) -> tuple[AnalyticsPublication, PublicationProof]:
    confirmed = (
        select(func.min(AutomaticDeliveryObservation.observed_at))
        .where(
            AutomaticDeliveryObservation.attempt_id == AutomaticDeliveryAttempt.id,
            AutomaticDeliveryObservation.send_number == AutomaticDeliveryAttempt.send_number,
            AutomaticDeliveryObservation.state == "published",
            AutomaticDeliveryObservation.provider_reference
            == AutomaticDeliveryAttempt.provider_reference,
        )
        .correlate(AutomaticDeliveryAttempt)
        .scalar_subquery()
    )
    result = await session.execute(
        select(
            AutomaticDeliveryAttempt, AutomaticDeliveryIntent, PublicationApproval, Draft, confirmed
        )
        .join(
            AutomaticDeliveryIntent,
            AutomaticDeliveryAttempt.intent_id == AutomaticDeliveryIntent.id,
        )
        .join(PublicationApproval, AutomaticDeliveryIntent.approval_id == PublicationApproval.id)
        .join(Draft, PublicationApproval.draft_id == Draft.id)
        .where(
            AutomaticDeliveryAttempt.id == attempt_id,
            AutomaticDeliveryAttempt.state == "published",
            AutomaticDeliveryAttempt.draft_id == Draft.id,
            AutomaticDeliveryIntent.draft_id == Draft.id,
        )
    )
    row = result.one_or_none()
    if row is None:
        raise PublicationNotVerified("Для попытки нет подтверждения публикации")
    attempt, intent, approval, draft, confirmed_at = row
    if confirmed_at is None or not attempt.provider_reference:
        raise PublicationNotVerified("Для попытки нет подтверждения публикации")
    try:
        request = _REQUEST.validate_python(attempt.request_snapshot)
    except ValidationError:
        raise PublicationNotVerified("Не удалось прочитать данные выпуска") from None
    if (
        request.attempt_id != attempt_id
        or request.route_id != intent.route_id
        or request.destination_id != intent.destination_id
        or request.destination_id != attempt.destination_id
        or request.destination_url != attempt.destination_url
        or request.destination_url != intent.destination_url
    ):
        raise PublicationNotVerified("Попытка относится к другому назначению")
    target = _approved_target(approval, attempt, request)
    confirmed_at = as_utc(confirmed_at)
    publication = await session.get(AnalyticsPublication, attempt_id)
    if publication is None:
        tags = list(dict.fromkeys((*request.tags, request.editorial_tag)))
        await session.execute(
            insert(AnalyticsPublication)
            .values(
                attempt_id=attempt_id,
                draft_id=draft.id,
                approval_id=approval.id,
                platform_id=target.platform_id,
                platform_name=target.platform_name,
                language=target.language,
                title=request.title,
                topic=await _confirmed_topic(session, draft),
                tags=[tag for tag in tags if tag is not None],
                source_url=request.source_url,
                adapter_key=attempt.adapter_key,
                provider_reference=attempt.provider_reference,
                provider_post_id=attempt.provider_post_id,
                confirmed_at=confirmed_at,
            )
            .on_conflict_do_nothing(index_elements=[AnalyticsPublication.attempt_id])
        )
        publication = await session.get_one(AnalyticsPublication, attempt_id)
    return publication, PublicationProof(
        attempt_id=attempt_id,
        route_id=intent.route_id,
        destination_id=target.destination_id,
        destination_url=request.destination_url,
        language=target.language,
        provider_reference=attempt.provider_reference,
        provider_post_id=attempt.provider_post_id,
        source_url=request.source_url,
        confirmed_at=confirmed_at,
        credential_ref=request.credential_ref,
    )
