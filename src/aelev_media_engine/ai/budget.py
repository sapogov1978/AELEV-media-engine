import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, String, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.jobs import as_utc

_AI_BUDGET_LOCK = 0x4145_4C45_5641_4942
_MAX_BIGINT = 2**63 - 1
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")


class AiUsageState(StrEnum):
    RESERVED = "reserved"
    SETTLED = "settled"
    CANCELLED = "cancelled"


class AiUsage(Base):
    __tablename__ = "ai_usage"
    __table_args__ = (
        CheckConstraint(
            "schema_version > 0 AND maximum_microusd > 0",
            name="ck_ai_usage_reservation",
        ),
        CheckConstraint(
            "(status = 'reserved' AND settled_at IS NULL AND actual_microusd IS NULL "
            "AND input_tokens IS NULL AND output_tokens IS NULL) "
            "OR (status = 'settled' AND settled_at IS NOT NULL "
            "AND actual_microusd IS NOT NULL AND actual_microusd >= 0 "
            "AND input_tokens IS NOT NULL AND input_tokens >= 0 "
            "AND output_tokens IS NOT NULL AND output_tokens >= 0) "
            "OR (status = 'cancelled' AND settled_at IS NOT NULL "
            "AND actual_microusd IS NOT NULL AND actual_microusd = 0 "
            "AND input_tokens IS NULL AND output_tokens IS NULL)",
            name="ck_ai_usage_outcome",
        ),
        Index("ix_ai_usage_reserved_at", "reserved_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    task: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    prompt_version: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int] = mapped_column(BigInteger)
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    maximum_microusd: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(9))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    actual_microusd: Mapped[int | None] = mapped_column(BigInteger)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)


@dataclass(frozen=True, slots=True)
class BudgetReservation:
    id: UUID


class BudgetExceeded(Exception):
    def __init__(self, retry_at: datetime) -> None:
        super().__init__("Исчерпан месячный бюджет ИИ")
        self.retry_at = retry_at


class BudgetSettlementConflict(ValueError):
    """Повтор расчёта содержит другой результат или резерв отсутствует."""


def _validate_amount(value: int, *, positive: bool = False) -> None:
    minimum = 1 if positive else 0
    if type(value) is not int or not minimum <= value <= _MAX_BIGINT:
        raise ValueError("Значение учёта бюджета ИИ вне допустимого диапазона")


def _validate_identifier(value: str, max_length: int) -> None:
    if not isinstance(value, str) or len(value) > max_length or not _IDENTIFIER.fullmatch(value):
        raise ValueError("Некорректные метаданные учёта бюджета ИИ")


async def _database_time(session: AsyncSession) -> datetime:
    return as_utc((await session.scalars(select(func.clock_timestamp()))).one())


def _month_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = datetime(now.year, now.month, 1, tzinfo=UTC)
    if start.month == 12:
        return start, start.replace(year=start.year + 1, month=1)
    return start, start.replace(month=start.month + 1)


class AiBudget:
    """Резервирование расходов по календарному месяцу UTC в целых микродолларах."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        monthly_limit_microusd: int,
        task_limits_microusd: Mapping[str, int] | None = None,
    ) -> None:
        _validate_amount(monthly_limit_microusd)
        self._sessions = sessions
        self._monthly_limit_microusd = monthly_limit_microusd
        self._task_limits_microusd = dict(task_limits_microusd or {})
        for task, limit in self._task_limits_microusd.items():
            _validate_identifier(task, 64)
            _validate_amount(limit)

    async def reserve(
        self,
        *,
        task: str,
        model: str,
        prompt_version: str,
        schema_version: int,
        maximum_microusd: int,
        now: datetime | None = None,
    ) -> BudgetReservation:
        _validate_identifier(task, 64)
        _validate_identifier(model, 128)
        _validate_identifier(prompt_version, 64)
        _validate_amount(schema_version, positive=True)
        _validate_amount(maximum_microusd, positive=True)
        task_limit = self._task_limits_microusd.get(task, self._monthly_limit_microusd)

        async with self._sessions.begin() as session:
            await session.execute(select(func.pg_advisory_xact_lock(_AI_BUDGET_LOCK)))
            # Ожидание блокировки может перейти на следующий календарный месяц.
            reserved_at = as_utc(now) if now is not None else await _database_time(session)
            start, end = _month_bounds(reserved_at)
            charge = func.coalesce(AiUsage.actual_microusd, AiUsage.maximum_microusd)
            total, task_total = (
                await session.execute(
                    select(
                        func.coalesce(func.sum(charge), 0),
                        func.coalesce(func.sum(charge).filter(AiUsage.task == task), 0),
                    ).where(AiUsage.reserved_at >= start, AiUsage.reserved_at < end)
                )
            ).one()
            if (
                total + maximum_microusd > self._monthly_limit_microusd
                or task_total + maximum_microusd > task_limit
            ):
                raise BudgetExceeded(end)
            reservation = BudgetReservation(uuid4())
            session.add(
                AiUsage(
                    id=reservation.id,
                    task=task,
                    model=model,
                    prompt_version=prompt_version,
                    schema_version=schema_version,
                    reserved_at=reserved_at,
                    maximum_microusd=maximum_microusd,
                    status=AiUsageState.RESERVED,
                )
            )
        return reservation

    async def settle(
        self,
        reservation: BudgetReservation,
        *,
        input_tokens: int,
        output_tokens: int,
        actual_microusd: int,
    ) -> None:
        """Записать подтверждённый расход, включая превышение предварительной оценки."""
        _validate_amount(input_tokens)
        _validate_amount(output_tokens)
        _validate_amount(actual_microusd)
        await self._finalize(
            reservation, AiUsageState.SETTLED, actual_microusd, input_tokens, output_tokens
        )

    async def cancel_unbilled(self, reservation: BudgetReservation) -> None:
        """Освободить резерв после подтверждения, что операция не тарифицировалась."""
        await self._finalize(reservation, AiUsageState.CANCELLED, 0, None, None)

    async def _finalize(
        self,
        reservation: BudgetReservation,
        status: AiUsageState,
        actual_microusd: int,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> None:
        async with self._sessions.begin() as session:
            await session.execute(select(func.pg_advisory_xact_lock(_AI_BUDGET_LOCK)))
            usage = await session.get(AiUsage, reservation.id)
            if usage is None:
                raise BudgetSettlementConflict("Резерв бюджета ИИ не найден")
            if usage.status != AiUsageState.RESERVED:
                if (
                    usage.status,
                    usage.actual_microusd,
                    usage.input_tokens,
                    usage.output_tokens,
                ) != (
                    status,
                    actual_microusd,
                    input_tokens,
                    output_tokens,
                ):
                    raise BudgetSettlementConflict(
                        "Резерв бюджета ИИ уже закрыт другим результатом"
                    )
                return

            usage.status = status
            usage.actual_microusd = actual_microusd
            usage.input_tokens = input_tokens
            usage.output_tokens = output_tokens
            usage.settled_at = max(usage.reserved_at, await _database_time(session))
