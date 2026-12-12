from collections import Counter, defaultdict
from enum import StrEnum
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft, MaterialKind
from aelev_media_engine.editorial.service import external_expires_at
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.freshness import effective_requeue
from aelev_media_engine.publication.media_plan import _delivery_results, _destinations
from aelev_media_engine.publication.models import (
    DELIVERY_CONTROL_ID,
    ExternalPublicationPlan,
    PublicationApproval,
    PublicationDeliveryControl,
    PublicationSchedule,
)
from aelev_media_engine.sources.models import Source, SourceRevision


class QueueStage(StrEnum):
    DESTINATIONS = "destinations"
    WAITING = "waiting"
    SENDING = "sending"
    REVIEW = "review"


async def queue_overview(session: AsyncSession) -> dict[str, object]:
    control = await session.get_one(PublicationDeliveryControl, DELIVERY_CONTROL_ID)
    rows = (
        await session.execute(
            select(
                Draft,
                PublicationSchedule.approval_id,
                effective_requeue(),
                Source.id,
                Source.display_name,
            )
            .join(PublicationSchedule, PublicationSchedule.draft_id == Draft.id)
            .outerjoin(ExternalPublicationPlan, ExternalPublicationPlan.draft_id == Draft.id)
            .outerjoin(SourceRevision, SourceRevision.id == Draft.source_revision_id)
            .outerjoin(Source, Source.id == SourceRevision.source_id)
        )
    ).all()
    deliveries = await _delivery_results(session, {row[0].id for row in rows}) if rows else {}
    approval_ids = {row[1] for row in rows}
    approval_ids.update(key[0] for draft in deliveries.values() for key in draft)
    approvals = {
        approval.id: approval
        for approval in await session.scalars(
            select(PublicationApproval).where(PublicationApproval.id.in_(approval_ids))
        )
    }
    now = utc_now()
    groups: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    total: Counter[str] = Counter()
    for draft, approval_id, requeued_at, source_id, source_name in rows:
        approval = approvals[approval_id]
        destinations = _destinations(approval, deliveries.get(draft.id, {}), approvals, {})
        if not destinations and approval.targets:
            continue
        states = {destination.state for destination in destinations}
        expires = external_expires_at(draft.kind, draft.published_at, requeued_at=requeued_at)
        if states & {"started", "reserved", "accepted", "unknown"}:
            stage = QueueStage.SENDING
        elif expires is not None and expires <= now:
            continue
        elif states and states <= {"published", "cancelled"} and approval.targets:
            continue
        elif draft.version != approval.draft_version or any(
            d.state == "absent" and d.rejection in {None, "invalid_post"} for d in destinations
        ):
            stage = QueueStage.REVIEW
        elif not approval.targets:
            stage = QueueStage.DESTINATIONS
        else:
            stage = QueueStage.WAITING
        host = urlsplit(draft.source_url).hostname if draft.source_url else None
        name = source_name or draft.source_name or host
        if not name:
            name = "Собственные посты" if draft.kind == MaterialKind.OWN else "Внешние материалы"
        groups[(str(source_id or name), name)][stage.value] += 1
        total[stage.value] += 1
    return {
        "paused": control.paused,
        "counts": dict(total),
        "sources": [
            {"name": name, "counts": dict(counts)}
            for (_, name), counts in sorted(groups.items(), key=lambda item: item[0][1].casefold())
        ],
    }
