from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.approval import get_preview
from aelev_media_engine.publication.automatic_content import append_publication_tags
from aelev_media_engine.publication.models import DELIVERY_CONTROL_ID, PublicationDeliveryControl
from aelev_media_engine.publication.registry import PublicationConflict, PublicationDeferred
from aelev_media_engine.publication.schemas import (
    DeliveryPause,
    ManualPublication,
    PublicationPreview,
)
from aelev_media_engine.security.access import Action, Principal, authorize, record_audit


async def get_pause(session: AsyncSession, principal: Principal) -> DeliveryPause:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    control = (
        await session.scalars(
            select(PublicationDeliveryControl).where(
                PublicationDeliveryControl.id == DELIVERY_CONTROL_ID
            )
        )
    ).one()
    return DeliveryPause(paused=control.paused)


async def set_pause(
    session: AsyncSession, principal: Principal, data: DeliveryPause
) -> DeliveryPause:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    control = (
        await session.scalars(
            select(PublicationDeliveryControl)
            .where(PublicationDeliveryControl.id == DELIVERY_CONTROL_ID)
            .with_for_update()
        )
    ).one()
    if control.paused != data.paused:
        control.paused = data.paused
        record_audit(
            session,
            actor_id=principal.actor_id,
            subject_id=control.id,
            action="publication.paused" if data.paused else "publication.resumed",
            now=utc_now(),
        )
    return data


async def require_delivery_active(session: AsyncSession) -> None:
    paused = (
        await session.scalars(
            select(PublicationDeliveryControl.paused)
            .where(PublicationDeliveryControl.id == DELIVERY_CONTROL_ID)
            .with_for_update(read=True)
        )
    ).one()
    if paused:
        raise PublicationDeferred("Публикации приостановлены")


async def get_manual_publication(
    session: AsyncSession, principal: Principal, draft_id: UUID, destination_id: UUID
) -> ManualPublication:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    await require_delivery_active(session)
    preview = await get_preview(session, principal, draft_id)
    source_url = await session.scalar(select(Draft.source_url).where(Draft.id == draft_id))
    return manual_material(preview, destination_id, source_url=source_url)


def manual_material(
    preview: PublicationPreview, destination_id: UUID, *, source_url: str | None
) -> ManualPublication:
    approval = preview.approval
    if approval is None or not approval.current:
        raise PublicationConflict("Согласуйте актуальные тексты и назначения публикации")
    target = next(
        (target for target in approval.targets if target.destination_id == destination_id), None
    )
    if target is None or target.mode != "manual":
        raise PublicationConflict("Для этого адреса нет согласованного ручного выпуска")
    localized = preview.languages[target.language]
    if localized.text is None or localized.revision_id != target.revision_id:
        raise PublicationConflict("Согласованный текст для этого адреса недоступен")
    return ManualPublication(
        platform=target.platform_name,
        destination_url=target.url,
        language=target.language,
        title=localized.title,
        text=append_publication_tags(localized.text, preview.tags),
        image=preview.image,
        source_url=source_url,
    )
