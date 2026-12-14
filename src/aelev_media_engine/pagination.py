from collections.abc import Callable
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

type ReportTotal = Callable[[int], None]


async def count_rows(session: AsyncSession, statement: Select[Any]) -> int:
    """Посчитать строки с теми же условиями до сортировки и выбора страницы."""
    return (
        await session.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
        or 0
    )
