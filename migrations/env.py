import asyncio

from alembic import context
from sqlalchemy.engine import Connection

from aelev_media_engine import (  # noqa: F401
    inbound_models,
    job_models,
    setup_db,  # noqa: F401
)
from aelev_media_engine.ai import budget as ai_budget  # noqa: F401
from aelev_media_engine.analytics import models as analytics_models  # noqa: F401
from aelev_media_engine.config import Settings
from aelev_media_engine.db import Base, create_engine
from aelev_media_engine.editorial import (
    development_news,  # noqa: F401
    review_models,  # noqa: F401
    selection_models,  # noqa: F401
)
from aelev_media_engine.editorial import models as editorial_models  # noqa: F401
from aelev_media_engine.editorial_bot import digest_models  # noqa: F401
from aelev_media_engine.editorial_bot import models as editorial_bot_models  # noqa: F401
from aelev_media_engine.publication import (
    automatic_models,  # noqa: F401
    control_route_models,  # noqa: F401
)
from aelev_media_engine.publication import models as publication_models  # noqa: F401
from aelev_media_engine.security import models  # noqa: F401
from aelev_media_engine.source_adapters.github import legacy_budget as source_budget  # noqa: F401
from aelev_media_engine.sources import models as source_models  # noqa: F401

metadata = Base.metadata


def _run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def _run_online() -> None:
    database_url = context.config.attributes.get("installation_database_url")
    settings = Settings(database_url=database_url) if database_url else Settings.from_environment()
    engine = create_engine(settings)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_migrations)
    finally:
        await engine.dispose()


def _run_offline() -> None:
    context.configure(dialect_name="postgresql", target_metadata=metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    _run_offline()
else:
    asyncio.run(_run_online())
