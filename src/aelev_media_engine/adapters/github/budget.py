from datetime import datetime, timedelta

from sqlalchemy import CheckConstraint, DateTime, SmallInteger, func, select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from aelev_media_engine.db import Base
from aelev_media_engine.jobs import as_utc
from aelev_media_engine.source_adapters.contracts import SourceRateLimited

MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR = 30
_WINDOW = timedelta(hours=1)
_STATE_ID = 1


class GitHubBudgetState(Base):
    __tablename__ = "github_request_budget"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_github_request_budget_singleton"),
        CheckConstraint(
            f"cardinality(attempt_times) <= {MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR}",
            name="ck_github_request_budget_size",
        ),
        CheckConstraint(
            "array_position(attempt_times, NULL) IS NULL",
            name="ck_github_request_budget_timestamps",
        ),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    attempt_times: Mapped[list[datetime]] = mapped_column(ARRAY(DateTime(timezone=True)))
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


async def _lock_budget(session: AsyncSession) -> GitHubBudgetState:
    query = select(GitHubBudgetState).where(GitHubBudgetState.id == _STATE_ID).with_for_update()
    state = await session.scalar(query)
    if state is not None:
        return state

    await session.execute(
        insert(GitHubBudgetState)
        .values(id=_STATE_ID, attempt_times=[])
        .on_conflict_do_nothing(index_elements=[GitHubBudgetState.id])
    )
    return (await session.scalars(query)).one()


class GitHubRequestBudget:
    """Общий бюджет попыток публичных запросов GitHub REST."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def reserve(self) -> None:
        async with self._sessions.begin() as session:
            state = await _lock_budget(session)
            # Время транзакции могло устареть, пока запрос ждал блокировку бюджета.
            clock = await session.execute(select(func.clock_timestamp()))
            now = as_utc(clock.scalar_one())
            attempts = [time for time in state.attempt_times if time > now - _WINDOW]
            retry_at = (
                min(attempts) + _WINDOW
                if len(attempts) >= MAX_PUBLIC_GITHUB_REQUESTS_PER_HOUR
                else None
            )
            if state.blocked_until is not None:
                if state.blocked_until > now:
                    retry_at = max(retry_at or now, state.blocked_until)
                else:
                    state.blocked_until = None
            if retry_at is None:
                attempts.append(now)
            state.attempt_times = attempts

        if retry_at is not None:
            raise SourceRateLimited(as_utc(retry_at))

    async def defer_until(self, retry_at: datetime) -> None:
        retry_at = as_utc(retry_at)
        async with self._sessions.begin() as session:
            state = await _lock_budget(session)
            if state.blocked_until is None or retry_at > state.blocked_until:
                state.blocked_until = retry_at
