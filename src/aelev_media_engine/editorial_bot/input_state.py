from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial_bot.models import EditorialBotInput
from aelev_media_engine.jobs import as_utc

_LIFETIME = timedelta(minutes=30)
_LOCK_NAMESPACE = 0x41454C56


async def lock_editorial_input(session: AsyncSession, actor_id: UUID) -> None:
    """Заблокировать ввод редактора до завершения транзакции."""
    key = int.from_bytes(sha256(actor_id.bytes).digest()[:4], "big", signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(_LOCK_NAMESPACE, key)))


async def current_input(
    session: AsyncSession, actor_id: UUID, *, now: datetime
) -> EditorialBotInput | None:
    """Прочитать текущий ввод в транзакции, которая удерживает блокировку редактора."""
    state = await session.get(EditorialBotInput, actor_id, populate_existing=True)
    if state is not None and state.expires_at <= as_utc(now):
        await session.delete(state)
        return None
    return state


async def begin_input(
    session: AsyncSession,
    actor_id: UUID,
    action: str,
    data: dict[str, JsonValue],
    *,
    now: datetime,
) -> UUID:
    """Заменить шаг ввода в транзакции, которая удерживает блокировку редактора."""
    state_id = uuid4()
    values = {
        "id": state_id,
        "action": action,
        "data": data,
        "expires_at": as_utc(now) + _LIFETIME,
    }
    await session.execute(
        insert(EditorialBotInput)
        .values(actor_id=actor_id, **values)
        .on_conflict_do_update(index_elements=[EditorialBotInput.actor_id], set_=values)
    )
    return state_id


async def clear_input(session: AsyncSession, actor_id: UUID) -> None:
    """Удалить шаг ввода в транзакции, которая удерживает блокировку редактора."""
    await session.execute(delete(EditorialBotInput).where(EditorialBotInput.actor_id == actor_id))
