import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, String, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.jobs import as_utc

_MAX_BIGINT = 2**63 - 1
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
_MODEL_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")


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
            "AND ((maximum_microusd IS NULL AND actual_microusd IS NULL) "
            "OR (maximum_microusd IS NOT NULL AND actual_microusd IS NOT NULL "
            "AND actual_microusd >= 0)) "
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
    maximum_microusd: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(9))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    actual_microusd: Mapped[int | None] = mapped_column(BigInteger)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)


@dataclass(frozen=True, slots=True)
class BudgetReservation:
    id: UUID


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


@dataclass(frozen=True, slots=True)
class MonthlyAiUsage:
    spent_microusd: int
    reserved_microusd: int
    unpriced_calls: int


async def monthly_ai_usage(session: AsyncSession, now: datetime) -> MonthlyAiUsage:
    start, end = _month_bounds(as_utc(now))
    spent, reserved, unpriced = (
        await session.execute(
            select(
                func.coalesce(func.sum(AiUsage.actual_microusd), 0),
                func.coalesce(
                    func.sum(AiUsage.maximum_microusd).filter(
                        AiUsage.status == AiUsageState.RESERVED
                    ),
                    0,
                ),
                func.count().filter(
                    AiUsage.status != AiUsageState.CANCELLED, AiUsage.maximum_microusd.is_(None)
                ),
            ).where(AiUsage.reserved_at >= start, AiUsage.reserved_at < end)
        )
    ).one()
    return MonthlyAiUsage(int(spent), int(reserved), unpriced)


class AiBudget:
    """Учёт вызовов модели и доступных оценок стоимости."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def reserve(
        self,
        *,
        task: str,
        model: str,
        prompt_version: str,
        schema_version: int,
        maximum_microusd: int | None,
        now: datetime | None = None,
    ) -> BudgetReservation:
        _validate_identifier(task, 64)
        if len(model) > 128 or not _MODEL_IDENTIFIER.fullmatch(model):
            raise ValueError("Некорректный идентификатор модели")
        _validate_identifier(prompt_version, 64)
        _validate_amount(schema_version, positive=True)
        if maximum_microusd is not None:
            _validate_amount(maximum_microusd, positive=True)

        async with self._sessions.begin() as session:
            reserved_at = as_utc(now) if now is not None else await _database_time(session)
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
        actual_microusd: int | None,
    ) -> None:
        """Записать подтверждённый расход, включая превышение предварительной оценки."""
        _validate_amount(input_tokens)
        _validate_amount(output_tokens)
        if actual_microusd is not None:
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
        actual_microusd: int | None,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> None:
        async with self._sessions.begin() as session:
            usage = await session.get(AiUsage, reservation.id, with_for_update=True)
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
