from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import NAMESPACE_OID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import Lease, lock_current_lease, utc_now
from aelev_media_engine.security.access import record_audit
from aelev_media_engine.security.models import SecurityAudit
from aelev_media_engine.worker import LostLease

type ModelAdmission = Callable[[], Awaitable[bool]]


async def record_model_admission(
    session: AsyncSession,
    lease: Lease,
    *,
    action: str,
    expires_at: datetime | None,
) -> bool:
    """Зафиксировать однократный допуск к операции в пределах активной попытки."""
    if not await lock_current_lease(session, lease, now=utc_now()):
        raise LostLease
    subject_id = uuid5(NAMESPACE_OID, f"{action}:{lease.token}")
    admitted = await session.scalar(
        select(SecurityAudit.id).where(
            SecurityAudit.action == action,
            SecurityAudit.subject_id == subject_id,
        )
    )
    now = utc_now()
    if admitted is not None or lease.expires_at <= now:
        raise LostLease
    if expires_at is not None and expires_at <= now:
        return False
    record_audit(
        session,
        actor_id=None,
        subject_id=subject_id,
        action=action,
        now=now,
    )
    return True
