import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from aelev_media_engine.ai.runtime import build_configured_job_handlers
from aelev_media_engine.analytics.api import build_analytics_router
from aelev_media_engine.api_docs import install_api_docs
from aelev_media_engine.config import Settings
from aelev_media_engine.db import Base, create_engine, create_sessions
from aelev_media_engine.editorial.api import build_editorial_router
from aelev_media_engine.editorial.development_news import DevelopmentNewsProvider
from aelev_media_engine.editorial.development_news_api import build_development_news_router
from aelev_media_engine.editorial.external_ranking import RANKING_KIND, ExternalRankingProvider
from aelev_media_engine.editorial.fact_check import FactCheckProvider
from aelev_media_engine.editorial.image_api import build_image_router
from aelev_media_engine.editorial.image_storage import (
    ImageStorage,
    ImageStorageSettings,
    S3ImageStorage,
)
from aelev_media_engine.editorial.language_settings import build_language_router
from aelev_media_engine.editorial.review_api import build_review_router
from aelev_media_engine.editorial.tags import build_tags_router
from aelev_media_engine.editorial.translation import TranslationProvider
from aelev_media_engine.editorial_bot.commands import build_command_handler
from aelev_media_engine.editorial_bot.digest import DigestSettings
from aelev_media_engine.editorial_bot.forward_preparation import ForwardCommentProvider
from aelev_media_engine.editorial_bot.ingress import build_editorial_bot_router
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.inbound import InboundSettings, build_inbound_router
from aelev_media_engine.operations.monitoring import build_monitoring_router
from aelev_media_engine.publication.api import build_publication_router
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.control_transport import ControlDeliveryAdapter
from aelev_media_engine.publication.publisher_runtime import configure_publication_runtime
from aelev_media_engine.security.accounts import build_accounts_router
from aelev_media_engine.security.api import build_security_router
from aelev_media_engine.sources.api import build_source_router
from aelev_media_engine.sources.schemas import SourceKind
from aelev_media_engine.web import build_web_router
from aelev_media_engine.web.overview import build_overview_router


def create_app(
    settings: Settings | None = None,
    *,
    inbound_settings: InboundSettings | None = None,
    translation_provider: TranslationProvider | None = None,
    fact_check_provider: FactCheckProvider | None = None,
    development_news_provider: DevelopmentNewsProvider | None = None,
    forward_comment_provider: ForwardCommentProvider | None = None,
    external_ranking_provider: ExternalRankingProvider | None = None,
    image_storage: ImageStorage | None = None,
    control_adapters: Mapping[str, ControlDeliveryAdapter] | None = None,
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
) -> FastAPI:
    configured = settings or Settings.from_environment()
    inbound = inbound_settings or InboundSettings.from_environment()
    editorial_bot = EditorialBotSettings.from_environment()
    editorial_bot_token = DigestSettings.from_environment().token
    if editorial_bot.webhook_secret is not None and editorial_bot.webhook_secret == (
        inbound.adapter_secret("telegram_webhook_secret")
    ):
        raise ValueError("Задайте разные секреты вебхуков редакции и источников Telegram")
    storage_settings = ImageStorageSettings.from_environment() if image_storage is None else None
    configured_storage = S3ImageStorage(storage_settings) if storage_settings is not None else None
    engine = create_engine(configured)
    sessions = create_sessions(engine)
    publication = configure_publication_runtime(
        sessions,
        build_configured_job_handlers(
            sessions,
            translation_provider=translation_provider,
            fact_check_provider=fact_check_provider,
            development_news_provider=development_news_provider,
            forward_comment_provider=forward_comment_provider,
            external_ranking_provider=external_ranking_provider,
            image_storage=image_storage or configured_storage,
        ),
        control_adapters=control_adapters,
        automatic_adapters=automatic_adapters,
        image_storage=image_storage or configured_storage,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            await publication.refresh()
            yield
        finally:
            if configured_storage is not None:
                configured_storage.close()
            await engine.dispose()

    app = FastAPI(
        title="AELEV Media Engine",
        lifespan=lifespan,
        docs_url=None,
        openapi_tags=[
            {"name": "default", "description": "Проверки состояния сервиса."},
            {"name": "authorization", "description": "Учётные записи, роли и сессии сервиса."},
            {"name": "webhooks", "description": "Входящие события внешних интеграций."},
            {"name": "internal-sources", "description": "Репозитории и новости разработки AELEV."},
            {"name": "external-sources", "description": "Сторонние каналы, ленты, сайты и ссылки."},
            {
                "name": "content",
                "description": "Приём материалов, языковые версии и редакторская проверка.",
            },
            {"name": "languages", "description": "Основной и рабочие языки редакции."},
            {"name": "tags", "description": "Реестр хештегов публикаций."},
            {"name": "channels", "description": "Площадки и адреса на языках редакции."},
            {"name": "approvals", "description": "Выбор площадок и согласование выпуска."},
            {"name": "analytics", "description": "История выпуска, метрики и отчёты."},
            {"name": "overview", "description": "Очередь выпуска и число подписчиков."},
            {
                "name": "distribution",
                "description": "Расписание, автоматические отправки, пауза и сверка.",
            },
        ],
    )
    app.include_router(build_security_router(sessions, bootstrap_token=configured.bootstrap_token))
    app.include_router(
        build_accounts_router(sessions, editorial_bot, bot_token=editorial_bot_token)
    )
    app.include_router(build_web_router(sessions))
    app.include_router(build_overview_router(sessions, publication.audience))
    app.include_router(build_analytics_router(sessions))
    app.include_router(build_monitoring_router(sessions))
    for kind in (SourceKind.DEVELOPMENT, SourceKind.EXTERNAL):
        app.include_router(build_source_router(sessions, kind=kind))
    app.include_router(build_development_news_router(sessions))
    app.include_router(build_editorial_router(sessions, image_storage or configured_storage))
    app.include_router(build_language_router(sessions))
    app.include_router(build_tags_router(sessions))
    ranked_external = RANKING_KIND in publication.handlers
    app.include_router(
        build_review_router(
            sessions,
            ranked_external=ranked_external,
            automatic_adapter_keys=publication.automatic_adapter_keys,
            automatic_adapters=publication.automatic_adapters,
            job_handlers=publication.handlers,
        )
    )
    app.include_router(
        build_publication_router(
            sessions,
            control_adapter_keys=publication.control_adapter_keys,
            automatic_adapter_keys=publication.automatic_adapter_keys,
            automatic_adapters=publication.automatic_adapters,
            control_validators=publication.control_validators,
            controls_without_lookup=publication.controls_without_lookup,
            refresh_adapters=publication.refresh,
            job_handlers=publication.handlers,
        )
    )
    app.include_router(build_image_router(sessions, image_storage or configured_storage))
    app.include_router(
        build_editorial_bot_router(
            sessions,
            editorial_bot,
            command_handler=build_command_handler(
                editorial_bot.webhook_secret,
                control_adapter_keys=publication.control_adapter_keys,
                control_validators=publication.control_validators,
                controls_without_lookup=publication.controls_without_lookup,
                refresh_adapters=publication.refresh,
                automatic_adapter_keys=publication.automatic_adapter_keys,
                automatic_adapters=publication.automatic_adapters,
                image_storage=image_storage or configured_storage,
                bot_token=editorial_bot_token,
                ranked_external=ranked_external,
            ),
            image_storage=image_storage or configured_storage,
            bot_token=editorial_bot_token,
            job_handlers=publication.handlers,
            automatic_adapter_keys=publication.automatic_adapter_keys,
            max_body_bytes=inbound.webhook_max_bytes,
        )
    )
    app.include_router(
        build_inbound_router(
            sessions,
            inbound,
            job_handlers=publication.handlers,
            automatic_adapter_keys=publication.automatic_adapter_keys,
            metrics_providers=publication.metrics_providers,
            refresh_adapters=publication.refresh,
        )
    )

    @app.get("/healthz", tags=["default"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", tags=["default"])
    async def readiness() -> JSONResponse:
        try:
            async with (
                asyncio.timeout(configured.readiness_timeout_seconds),
                engine.connect() as connection,
            ):
                for table in Base.metadata.sorted_tables:
                    await connection.execute(select(table).limit(0))
        except (SQLAlchemyError, TimeoutError):
            return JSONResponse({"status": "not_ready"}, status_code=503)
        return JSONResponse({"status": "ready"})

    install_api_docs(app)
    return app
