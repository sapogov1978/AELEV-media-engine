from collections.abc import Mapping

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.translation import TranslationProvider, build_translation_handler
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.jobs import Lease
from aelev_media_engine.source_sync import SOURCE_REFRESH_KIND, prepare_source_refresh
from aelev_media_engine.sources.service import SOURCE_REVISION_KIND, prepare_source_revision
from aelev_media_engine.worker import InvalidJobPayload, JobHandler, PreparedHandler

PROBE_KIND = "system.database_probe"


async def database_probe(session: AsyncSession, lease: Lease) -> None:
    if lease.payload:
        raise InvalidJobPayload("Проверка базы принимает пустой объект")
    await session.execute(text("SELECT 1"))


JOB_HANDLERS: Mapping[str, JobHandler] = {
    PROBE_KIND: database_probe,
    SOURCE_REVISION_KIND: prepare_source_revision,
    SOURCE_REFRESH_KIND: PreparedHandler(prepare_source_refresh),
}


def build_job_handlers(provider: TranslationProvider | None) -> Mapping[str, JobHandler]:
    if provider is None:
        return JOB_HANDLERS
    return {**JOB_HANDLERS, TRANSLATION_KIND: build_translation_handler(provider)}
