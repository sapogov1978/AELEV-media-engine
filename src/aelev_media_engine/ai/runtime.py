from collections.abc import Mapping
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.ai.anthropic import AnthropicMessages
from aelev_media_engine.ai.budget import AiBudget
from aelev_media_engine.ai.compatible import ChatCompletions
from aelev_media_engine.ai.editorial import OpenAIEditorialProvider
from aelev_media_engine.ai.responses import OpenAIResponses
from aelev_media_engine.ai.settings import HOSTED_ENDPOINTS, OpenAISettings
from aelev_media_engine.editorial.development_news import DevelopmentNewsProvider
from aelev_media_engine.editorial.external_preparation import (
    EXTERNAL_PREPARATION_KIND,
    build_external_preparation_handler,
)
from aelev_media_engine.editorial.external_ranking import (
    RANKING_KIND,
    ExternalRankingProvider,
    build_external_ranking_handler,
)
from aelev_media_engine.editorial.fact_check import FactCheckProvider
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.story_context import document_context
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
from aelev_media_engine.publication.variant_jobs import ShorteningProvider, build_shortening_handler
from aelev_media_engine.publication.variants import VARIANT_JOB
from aelev_media_engine.source_adapters.github.sources import _github_web_reader
from aelev_media_engine.source_sync import _transport
from aelev_media_engine.worker import JobHandler


def model_client(settings: OpenAISettings) -> OpenAIResponses | None:
    if settings.api_base == HOSTED_ENDPOINTS["anthropic"]:
        return AnthropicMessages(settings.api_key) if settings.api_key else None
    if settings.api_base:
        return ChatCompletions(
            settings.api_base, settings.api_key, response_format=settings.chat_format
        )
    if settings.api_key is None or not settings.api_key.get_secret_value().strip():
        return None
    return OpenAIResponses(settings.api_key)


def create_openai_provider(
    sessions: async_sessionmaker[AsyncSession],
    settings: OpenAISettings | None = None,
) -> OpenAIEditorialProvider | None:
    settings = settings or OpenAISettings.from_environment()
    responses = model_client(settings)
    if responses is None:
        return None
    return OpenAIEditorialProvider(settings, responses, AiBudget(sessions))


def build_configured_job_handlers(
    sessions: async_sessionmaker[AsyncSession],
    *,
    translation_provider: TranslationProvider | None = None,
    fact_check_provider: FactCheckProvider | None = None,
    development_news_provider: DevelopmentNewsProvider | None = None,
    forward_comment_provider: ForwardCommentProvider | None = None,
    external_ranking_provider: ExternalRankingProvider | None = None,
    shortening_provider: ShorteningProvider | None = None,
    image_storage: ImageStorage | None = None,
    openai_settings: OpenAISettings | None = None,
) -> Mapping[str, JobHandler]:
    configured = (
        create_openai_provider(sessions, openai_settings)
        if translation_provider is None
        or fact_check_provider is None
        or development_news_provider is None
        or forward_comment_provider is None
        or external_ranking_provider is None
        or shortening_provider is None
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
            automatic_external=configured is not None,
            development_documents=partial(
                document_context, _github_web_reader("development", _transport())
            )
            if configured and development_news_provider is None
            else None,
        )
    )
    if configured is not None:
        handlers[EXTERNAL_PREPARATION_KIND] = build_external_preparation_handler(
            configured, image_storage=image_storage
        )
    shortener = shortening_provider if shortening_provider is not None else configured
    if shortener is not None:
        handlers[VARIANT_JOB] = build_shortening_handler(shortener)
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
    handlers[BACKUP_JOB_KIND] = build_backup_handler(BackupJobSettings.from_environment())
    return handlers
