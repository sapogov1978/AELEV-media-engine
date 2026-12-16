from collections.abc import Mapping

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from aelev_media_engine.editorial.development_news import (
    DEVELOPMENT_NEWS_KIND,
    RESELECT_NEWS_KIND,
    DevelopmentNewsProvider,
    DocumentLoader,
    build_development_news_handler,
)
from aelev_media_engine.editorial.fact_check import FactCheckProvider, build_fact_check_handler
from aelev_media_engine.editorial.fact_check_jobs import FACT_CHECK_KIND
from aelev_media_engine.editorial.selection import (
    SELECTION_KIND,
    SelectionProvider,
    build_selection_handler,
)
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


def build_job_handlers(
    provider: TranslationProvider | None,
    *,
    fact_check_provider: FactCheckProvider | None = None,
    development_news_provider: DevelopmentNewsProvider | None = None,
    selection_provider: SelectionProvider | None = None,
    automatic_external: bool = False,
    development_documents: DocumentLoader | None = None,
) -> Mapping[str, JobHandler]:
    handlers = dict(JOB_HANDLERS)
    if provider is not None:
        handlers[TRANSLATION_KIND] = build_translation_handler(provider)
    if fact_check_provider is not None:
        handlers[FACT_CHECK_KIND] = build_fact_check_handler(fact_check_provider)
    if development_news_provider is not None:
        handlers[DEVELOPMENT_NEWS_KIND] = build_development_news_handler(
            development_news_provider, documents=development_documents
        )
        handlers[RESELECT_NEWS_KIND] = handlers[DEVELOPMENT_NEWS_KIND]
    if selection_provider is not None:
        handlers[SELECTION_KIND] = build_selection_handler(
            selection_provider, automatic=automatic_external
        )
    return handlers
