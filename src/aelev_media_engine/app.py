import asyncio
import hmac
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from importlib.metadata import version

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from aelev_media_engine.adapters.discovery import adapter_modules
from aelev_media_engine.ai.runtime import build_configured_job_handlers
from aelev_media_engine.ai.settings import OpenAISettings
from aelev_media_engine.analytics.api import build_analytics_router
from aelev_media_engine.analytics.audience import AudienceOverview
from aelev_media_engine.analytics.jobs import METRICS_COLLECTION_KIND
from aelev_media_engine.api_docs import install_api_docs
from aelev_media_engine.config import Settings
from aelev_media_engine.db import check_schema, create_engine, create_sessions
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
from aelev_media_engine.editorial_bot.forms import build_form_router
from aelev_media_engine.editorial_bot.forward_preparation import ForwardCommentProvider
from aelev_media_engine.editorial_bot.ingress import build_editorial_bot_router
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.inbound import InboundSettings, build_inbound_router
from aelev_media_engine.operations.api import build_operations_router
from aelev_media_engine.operations.backup_job import BACKUP_JOB_KIND
from aelev_media_engine.operations.monitoring import build_monitoring_router
from aelev_media_engine.publication.api import build_publication_router
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryAdapter
from aelev_media_engine.publication.control_transport import ControlDeliveryAdapter
from aelev_media_engine.publication.publisher_runtime import configure_publication_runtime
from aelev_media_engine.publication.variant_jobs import ShorteningProvider
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.security.accounts import build_accounts_router
from aelev_media_engine.security.api import build_security_router
from aelev_media_engine.setup_config import SetupStore
from aelev_media_engine.setup_db import InstallationError
from aelev_media_engine.setup_state import (
    SettingsStore,
    check_unencrypted_start,
    installation_proof,
)
from aelev_media_engine.setup_web import build_settings_router, check_model, check_storage
from aelev_media_engine.sources.api import build_source_router
from aelev_media_engine.sources.schemas import SourceKind
from aelev_media_engine.web import build_web_router
from aelev_media_engine.web.overview import build_overview_router
from aelev_media_engine.worker import run_batch

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    inbound_settings: InboundSettings | None = None,
    translation_provider: TranslationProvider | None = None,
    fact_check_provider: FactCheckProvider | None = None,
    development_news_provider: DevelopmentNewsProvider | None = None,
    forward_comment_provider: ForwardCommentProvider | None = None,
    external_ranking_provider: ExternalRankingProvider | None = None,
    shortening_provider: ShorteningProvider | None = None,
    image_storage: ImageStorage | None = None,
    control_adapters: Mapping[str, ControlDeliveryAdapter] | None = None,
    automatic_adapters: Mapping[str, AutomaticDeliveryAdapter] | None = None,
    openai_settings: OpenAISettings | None = None,
    installation_store: SettingsStore | None = None,
    worker_interval: int | None = None,
    image_storage_settings: ImageStorageSettings | None = None,
) -> FastAPI:
    configured = settings or Settings.from_environment()
    inbound = inbound_settings or InboundSettings.from_environment()
    editorial_bot = EditorialBotSettings.from_environment()
    editorial_bot_token = DigestSettings.from_environment().token
    if editorial_bot.webhook_secret is not None and editorial_bot.webhook_secret == (
        inbound.adapter_secret("telegram_webhook_secret")
    ):
        raise ValueError("Задайте разные секреты вебхуков редакции и источников Telegram")
    storage_settings = image_storage_settings
    if image_storage is not None:
        storage_settings = None
    elif installation_store is None and storage_settings is None:
        storage_settings = ImageStorageSettings.from_environment()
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
            shortening_provider=shortening_provider,
            image_storage=image_storage or configured_storage,
            openai_settings=openai_settings,
        ),
        control_adapters=control_adapters,
        automatic_adapters=automatic_adapters,
        image_storage=image_storage or configured_storage,
    )

    async def local_worker(stop: asyncio.Event, interval: int) -> None:
        schedule = schedule_for(
            publication.handlers,
            automatic_adapter_keys=publication.automatic_adapter_keys,
            automatic_adapters=publication.automatic_adapters,
            metrics_providers=publication.metrics_providers,
        )
        while not stop.is_set():
            try:
                await publication.refresh()
                await run_batch(
                    sessions,
                    publication.handlers,
                    max_jobs=inbound.tick_max_jobs,
                    max_seconds=inbound.tick_max_seconds,
                    schedule_due=schedule,
                    background_kinds=frozenset((METRICS_COLLECTION_KIND, BACKUP_JOB_KIND)),
                )
            except SQLAlchemyError:
                logger.warning("Фоновый процесс ждёт подключения к базе")
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop = asyncio.Event()
        worker = None
        try:
            if settings is None and installation_store is None:
                await check_unencrypted_start(engine)
            await publication.refresh()
            if worker_interval is not None:
                worker = asyncio.create_task(local_worker(stop, worker_interval))
            yield
        finally:
            stop.set()
            if worker is not None:
                await worker
            if configured_storage is not None:
                configured_storage.close()
            await engine.dispose()

    app = FastAPI(
        title="AELEV Media Engine",
        version=version("aelev-media-engine"),
        lifespan=lifespan,
        docs_url=None,
        openapi_tags=[
            {"name": "default", "description": "Проверки состояния сервиса."},
            {"name": "authorization", "description": "Учётные записи, роли и сессии сервиса."},
            {"name": "webhooks", "description": "Входящие события внешних интеграций."},
            {"name": "internal-sources", "description": "Репозитории и новости разработки."},
            {"name": "external-sources", "description": "Сторонние каналы, ленты, сайты и ссылки."},
            {
                "name": "content",
                "description": "Приём материалов, языковые версии и редакторская проверка.",
            },
            {"name": "languages", "description": "Основной и рабочие языки редакции."},
            {"name": "settings", "description": "Настройки установки."},
            {"name": "tags", "description": "Реестр хештегов публикаций."},
            {"name": "channels", "description": "Площадки и адреса на языках редакции."},
            {"name": "approvals", "description": "Выбор площадок и согласование выпуска."},
            {"name": "system", "description": "Задания, ошибки, резервные копии и аудит."},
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
    for module in adapter_modules("integration"):
        account_router = getattr(module, "build_account_router", None)
        if account_router is not None:
            app.include_router(account_router(sessions, publication.refresh))
    app.include_router(build_web_router(sessions))
    app.include_router(build_form_router(sessions, editorial_bot_token))
    app.include_router(build_settings_router(sessions, configured, installation_store))
    audience_overview = AudienceOverview(publication.audience)
    app.include_router(build_overview_router(sessions, audience_overview))
    app.include_router(build_analytics_router(sessions, ai=openai_settings))
    app.include_router(build_operations_router(sessions))
    app.include_router(build_monitoring_router(sessions, ai=openai_settings))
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
                public_origin=editorial_bot.public_origin,
                audience=audience_overview,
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
            automatic_adapters=publication.automatic_adapters,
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
                await check_schema(connection)
        except (SQLAlchemyError, TimeoutError):
            return JSONResponse({"status": "not_ready"}, status_code=503)
        return JSONResponse({"status": "ready"})

    if installation_store is not None:
        proof_store = installation_store

        @app.get("/internal/installation-proof", include_in_schema=False)
        async def prove_installation(
            request: Request, nonce: str = Query(pattern=r"^[a-f0-9]{32}$")
        ) -> JSONResponse:
            key = (
                proof_store.key.read_bytes()
                if isinstance(proof_store, SetupStore)
                else proof_store.key
            )
            supplied = request.headers.get("X-AELEV-Installation-Probe", "")
            if not hmac.compare_digest(
                supplied.encode(), installation_proof(key, nonce, request=True).encode()
            ):
                return JSONResponse({"status": "not_found"}, status_code=404)
            ready = await readiness()
            if ready.status_code != 200:
                return ready
            installation = await proof_store.read()
            if installation is None:
                return JSONResponse({"status": "not_ready"}, status_code=503)
            failure = None
            try:
                await check_storage(installation.storage)
            except InstallationError:
                failure = "storage"
            if failure is None:
                try:
                    await check_model(installation.model)
                except InstallationError:
                    failure = "model"
            return JSONResponse(
                {"proof": installation_proof(key, nonce), "failure": failure},
                headers={"Cache-Control": "no-store"},
            )

    install_api_docs(app)
    return app
