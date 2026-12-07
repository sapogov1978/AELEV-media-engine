from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.ai.budget import AiBudget
from aelev_media_engine.ai.editorial import OpenAIEditorialProvider
from aelev_media_engine.ai.responses import OpenAIResponses
from aelev_media_engine.ai.settings import OpenAISettings, microusd
from aelev_media_engine.editorial.development_news import DevelopmentNewsProvider
from aelev_media_engine.editorial.external_ranking import (
    RANKING_KIND,
    ExternalRankingProvider,
    build_external_ranking_handler,
)
from aelev_media_engine.editorial.fact_check import FactCheckProvider
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.translation import TranslationProvider
from aelev_media_engine.editorial_bot.digest import (
    DIGEST_KIND,
    DigestSettings,
    build_digest_handler,
)
from aelev_media_engine.editorial_bot.forward_preparation import (
    FORWARD_PREPARATION_KIND,
    ForwardCommentProvider,
    build_forward_preparation_handler,
)
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.operations.backup_job import (
    BACKUP_JOB_KIND,
    BackupJobSettings,
    build_backup_handler,
)
from aelev_media_engine.worker import JobHandler


def create_openai_provider(
    sessions: async_sessionmaker[AsyncSession],
) -> OpenAIEditorialProvider | None:
    settings = OpenAISettings.from_environment()
    if settings.api_key is None or not settings.api_key.get_secret_value().strip():
        return None
    for model in {
        settings.translation_model,
        settings.fact_check_model,
        settings.evidence_model,
        settings.development_news_model,
        settings.selection_model,
        settings.forward_comment_model,
    }:
        settings.price(model)
    limits: dict[str, int] = {
        task: microusd(amount) for task, amount in settings.task_limits_usd.items()
    }
    return OpenAIEditorialProvider(
        settings,
        OpenAIResponses(settings.api_key),
        AiBudget(
            sessions,
            monthly_limit_microusd=microusd(settings.monthly_budget_usd),
            task_limits_microusd=limits,
        ),
    )


def build_configured_job_handlers(
    sessions: async_sessionmaker[AsyncSession],
    *,
    translation_provider: TranslationProvider | None = None,
    fact_check_provider: FactCheckProvider | None = None,
    development_news_provider: DevelopmentNewsProvider | None = None,
    forward_comment_provider: ForwardCommentProvider | None = None,
    external_ranking_provider: ExternalRankingProvider | None = None,
    image_storage: ImageStorage | None = None,
) -> Mapping[str, JobHandler]:
    configured = (
        create_openai_provider(sessions)
        if translation_provider is None
        or fact_check_provider is None
        or development_news_provider is None
        or forward_comment_provider is None
        or external_ranking_provider is None
        else None
    )
    handlers = dict(
        build_job_handlers(
            translation_provider if translation_provider is not None else configured,
            fact_check_provider=fact_check_provider
            if fact_check_provider is not None
            else configured,
            development_news_provider=(
                development_news_provider if development_news_provider is not None else configured
            ),
            selection_provider=configured,
        )
    )
    ranker = external_ranking_provider if external_ranking_provider is not None else configured
    if ranker is not None:
        handlers[RANKING_KIND] = build_external_ranking_handler(ranker)
    forward_provider = (
        forward_comment_provider if forward_comment_provider is not None else configured
    )
    if forward_provider is not None:
        handlers[FORWARD_PREPARATION_KIND] = build_forward_preparation_handler(
            forward_provider, image_storage=image_storage
        )
    digest = DigestSettings.from_environment()
    if digest.token is not None:
        handlers[DIGEST_KIND] = build_digest_handler(digest)
    backup = BackupJobSettings.from_environment()
    if backup.enabled:
        handlers[BACKUP_JOB_KIND] = build_backup_handler(backup)
    return handlers
