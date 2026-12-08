from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from aelev_media_engine.config import Settings


class Base(DeclarativeBase):
    pass


async def check_schema(connection: AsyncConnection) -> None:
    probes = (
        select(func.count()).select_from(select(table).limit(0).subquery()).scalar_subquery()
        for table in Base.metadata.sorted_tables
    )
    await connection.execute(select(*probes))


def create_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.sqlalchemy_url(),
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={"connect_timeout": 3},
    )


def create_sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
