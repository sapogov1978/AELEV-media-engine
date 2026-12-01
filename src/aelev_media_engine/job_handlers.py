from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.jobs import Lease
from aelev_media_engine.worker import InvalidJobPayload

PROBE_KIND = "system.database_probe"


async def database_probe(session: AsyncSession, lease: Lease) -> None:
    if lease.payload:
        raise InvalidJobPayload("Проверка базы принимает пустой объект")
    await session.execute(text("SELECT 1"))
