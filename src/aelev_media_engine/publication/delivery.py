from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.models import DELIVERY_CONTROL_ID, PublicationDeliveryControl
from aelev_media_engine.publication.registry import PublicationConflict, PublicationDeferred
from aelev_media_engine.publication.schemas import DeliveryPause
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
    session: AsyncSession,
    principal: Principal,
    data: DeliveryPause,
    *,
    expected_paused: bool | None = None,
) -> DeliveryPause:
    authorize(principal, Action.MANAGE_PUBLICATIONS)
    control = (
        await session.scalars(
            select(PublicationDeliveryControl)
            .where(PublicationDeliveryControl.id == DELIVERY_CONTROL_ID)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()
    if expected_paused is not None and control.paused != expected_paused:
        raise PublicationConflict("Режим выпуска изменился. Откройте раздел снова.")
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
