"""Мастер первого запуска и настройки администратора."""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from functools import partial
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import SecretStr, ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aelev_media_engine.ai.compatible import SearchUnavailable, search_urls
from aelev_media_engine.ai.responses import ResponsesError
from aelev_media_engine.ai.runtime import model_client
from aelev_media_engine.ai.settings import (
    HOSTED_ENDPOINTS,
    SOL_MODEL,
    ModelPrice,
    OpenAISettings,
    reasoning_options,
)
from aelev_media_engine.api_docs import json_request_body, read_json_request
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine, create_sessions
from aelev_media_engine.editorial.image_storage import (
    ImageStorageSettings,
    ImageStorageUnavailable,
    S3ImageStorage,
)
from aelev_media_engine.editorial_bot.digest import DigestSettings
from aelev_media_engine.editorial_bot.settings import EditorialBotSettings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.runtime_environment import runtime_overrides
from aelev_media_engine.security.access import Action, permits
from aelev_media_engine.security.account_email import InvitationMailer
from aelev_media_engine.security.api import (
    BearerCredentials,
    require_api_session,
)
from aelev_media_engine.setup_components import GROUPS, component_view
from aelev_media_engine.setup_config import (
    ComponentsInput,
    DatabaseInput,
    DeploymentInput,
    InstallationInput,
    InstalledConfiguration,
    ModelConnection,
    ModelInput,
    SettingsUpdate,
    SetupInput,
    SetupStore,
    WorkerInput,
    component_environment,
)
from aelev_media_engine.setup_db import (
    InstallationError,
    check_database,
    initialize_database,
    resolve_database,
)
from aelev_media_engine.setup_delivery import (
    BOT_NAME,
    BOT_SECRET,
    BOT_TOKEN,
    attach_bot,
    confirm_deployment,
    confirm_web_address,
    installation_checks,
    prepare_bot,
    register_editorial_bot,
)
from aelev_media_engine.setup_model_catalog import available_models, checked_endpoint
from aelev_media_engine.setup_state import (
    INSTALLATION_KEY,
    DatabaseSetupStore,
    SettingsStore,
    configuration_from_environment,
)
from aelev_media_engine.web import _ASSET_DIRECTORY, _DIRECTORY, _HEADERS


def openai_settings(data: ModelInput) -> OpenAISettings:
    if data.provider == "disabled":
        return OpenAISettings()
    prices = {}
    if (data.input_price is None) != (data.output_price is None):
        raise InstallationError("Укажите стоимость входных и выходных токенов.")
    endpoint = checked_endpoint(data)
    if data.input_price is not None and data.output_price is not None:
        search_limit, fixed_search_tokens = 0, 0
        if data.provider == "openai":
            known = OpenAISettings().price(data.model)
            search_limit = known.search_input_tokens_per_call if known else 1_000_000
            fixed_search_tokens = known.fixed_search_input_tokens_per_call if known else 0
        prices[data.model] = ModelPrice(
            input_usd_per_million=data.input_price,
            output_usd_per_million=data.output_price,
            search_input_tokens_per_call=search_limit,
            fixed_search_input_tokens_per_call=fixed_search_tokens,
        )
    if data.provider == "ollama" and not prices and not data.model.endswith((":cloud", "-cloud")):
        prices[data.model] = ModelPrice(
            input_usd_per_million=Decimal(0), output_usd_per_million=Decimal(0)
        )
    settings = OpenAISettings(
        api_key=data.api_key,
        api_base=endpoint,
        chat_format=data.chat_format
        or ("json_schema" if data.provider == "gemini" else "json_object"),
        search_url=data.search_url,
        monthly_budget_usd=data.monthly_budget_usd,
        translation_model=data.model,
        fact_check_model=data.model,
        evidence_model=data.model,
        development_news_model=data.model if endpoint else SOL_MODEL,
        selection_model=data.model,
        forward_comment_model=data.model,
        model_prices=prices,
    )
    if roles := data.development:
        return settings.model_copy(
            update={
                "development_editor_model": roles.editor_model,
                "development_reviewer_model": roles.reviewer_model,
                "development_reviewer_effort": roles.reviewer_effort,
                "development_news_model": roles.writer_model,
                "development_editor_effort": roles.editor_effort,
                "development_news_effort": roles.writer_effort,
            }
        )
    return settings


def installation_ai_settings(config: InstalledConfiguration) -> OpenAISettings:
    selected = openai_settings(config.model)
    if not config.environment_installation:
        return selected
    previous = OpenAISettings.from_environment()
    overrides = {
        "selection_topics": previous.selection_topics,
        "evidence_domains": previous.evidence_domains,
        "task_limits_usd": previous.task_limits_usd,
    }
    if config.keep_task_models:
        overrides.update(
            {
                name: getattr(previous, name)
                for name in OpenAISettings.model_fields
                if name.endswith(("_model", "_effort"))
                and name != "translation_model"
                and not (config.model.development and name.startswith("development_"))
            }
        )
        overrides["model_prices"] = previous.model_prices
    return selected.model_copy(update=overrides)


async def check_model(data: ModelInput) -> ModelInput:
    if data.provider == "disabled":
        return data
    catalog = await available_models(data)
    if data.model not in catalog:
        raise InstallationError("Выбранная модель недоступна. Загрузите список моделей снова.")
    if data.development is not None and any(
        name not in catalog
        for name in (
            data.development.editor_model,
            data.development.writer_model,
            data.development.reviewer_model,
        )
    ):
        raise InstallationError("Проверьте доступ к моделям всех трёх ролей.")
    if price := catalog[data.model]:
        data = data.model_copy(
            update={
                "input_price": price.input_usd_per_million,
                "output_price": price.output_usd_per_million,
            }
        )
    settings = openai_settings(data)
    try:
        client = model_client(settings)
        if client is None:
            raise InstallationError("Проверьте ключ API и подключение к модели.")
        result = await client.request_structured(
            model=data.model,
            instructions="Reply in the requested JSON format. Set connected to true.",
            input_text="Connection check.",
            schema_name="connection_check",
            schema={
                "type": "object",
                "properties": {"connected": {"type": "boolean"}},
                "required": ["connected"],
                "additionalProperties": False,
            },
            max_output_tokens=1024 if data.provider in HOSTED_ENDPOINTS else 256,
        )
    except ResponsesError:
        raise InstallationError(
            "Модель не прошла проверку ответа. Выберите другую модель или проверьте подключение."
        ) from None
    if result.data.get("connected") is not True:
        raise InstallationError("Модель вернула ответ в непредусмотренном формате.")
    if settings.search_url:
        try:
            await search_urls(settings.search_url, "PostgreSQL", ("postgresql.org",))
        except SearchUnavailable:
            raise InstallationError("Проверьте адрес поиска и доступ к ответам JSON.") from None
    return data


async def model_options(data: ModelConnection) -> dict[str, list[dict[str, object]]]:
    return {
        "models": [
            {
                "id": name,
                "priced": price is not None,
                **(
                    {"efforts": reasoning_options(name)}
                    if data.provider == "openai" and reasoning_options(name)
                    else {}
                ),
            }
            for name, price in (await available_models(data)).items()
        ]
    }


def with_saved_model_key[T: ModelConnection](data: T, saved: ModelInput) -> T:
    if data.provider == "disabled":
        return data.model_copy(update={"api_key": None})
    if (
        data.api_key is None
        and data.provider == saved.provider
        and data.endpoint() == saved.endpoint()
    ):
        return data.model_copy(update={"api_key": saved.api_key})
    return data


async def check_storage(settings: ImageStorageSettings | None, *, read_write: bool = False) -> None:
    if settings is None:
        return
    storage = S3ImageStorage(settings)
    try:
        if read_write:
            key = f"installation-check/{uuid4().hex}.txt"
            content = b"AELEV Media Engine"
            try:
                await storage.put(key, content, "text/plain")
                if await storage.get(key, len(content)) != content:
                    raise ImageStorageUnavailable("Содержимое проверочного файла изменилось.")
            finally:
                await storage.delete(key)
        else:
            await storage.check_bucket()
    except ImageStorageUnavailable:
        detail = (
            "Проверьте права на запись, чтение и удаление проверочного файла в бакете S3."
            if read_write
            else "S3 не открыл бакет. Проверьте адрес, бакет и ключи."
        )
        raise InstallationError(detail) from None
    finally:
        storage.close()


def _check_components(environment: Mapping[str, str]) -> InvitationMailer | None:
    with runtime_overrides(environment):
        mailer = None
        try:
            inbound = InboundSettings.from_environment()
        except (ValidationError, ValueError):
            raise InstallationError(
                "Проверьте параметры приёма вебхуков и запуска задач на сервере."
            ) from None
        try:
            bot = EditorialBotSettings.from_environment()
            notifications = DigestSettings.from_environment()
        except (ValidationError, ValueError):
            raise InstallationError("Проверьте настройки бота.") from None
        if bot.webhook_secret is not None and bot.webhook_secret == inbound.adapter_secret(
            "telegram_webhook_secret"
        ):
            raise InstallationError("Задайте разные секреты для бота и событий каналов Telegram.")
        if notifications.token and not all(
            (bot.bot_username, bot.webhook_secret, bot.public_origin)
        ):
            raise InstallationError("Для бота укажите имя, секрет вебхука и адрес сервиса HTTPS.")
        if any(
            environment.get(f"AELEV_MEDIA_{name}")
            for name in (
                "SMTP_HOST",
                "SMTP_PORT",
                "SMTP_SECURITY",
                "EMAIL_FROM",
                "SMTP_USERNAME",
                "SMTP_PASSWORD",
            )
        ):
            try:
                mailer = InvitationMailer.configured()
            except HTTPException as error:
                raise InstallationError(str(error.detail)) from None
        return mailer


async def check_mail_connection(mailer: InvitationMailer) -> None:
    try:
        await mailer.check_connection()
    except OSError:
        raise InstallationError("SMTP не ответил или отклонил вход. Проверьте настройки.") from None


def _wizard_origin(data: DeploymentInput) -> str:
    origin = data.public_url
    if (
        not origin
        or not origin.startswith("https://")
        or urlsplit(origin).hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise InstallationError("Укажите публичный HTTPS-адрес приложения для бота Telegram.")
    return origin


def _check_worker(data: WorkerInput, public_url: str | None, *, wizard: bool = False) -> None:
    if data.mode != "external":
        return
    if (
        not public_url
        or not public_url.startswith("https://")
        or urlsplit(public_url).hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise InstallationError("Для планировщика укажите публичный HTTPS-адрес.")
    if wizard and data.provider == "scheduler" and not data.settings_url:
        raise InstallationError("Укажите ссылку на настройки планировщика.")
    if not wizard and data.tick_secret is None:
        raise InstallationError("Укажите ключ доступа для планировщика.")


class BotInput(SetupInput):
    token: SecretStr
    deployment: DeploymentInput


class WorkerCheck(SetupInput):
    worker: WorkerInput
    deployment: DeploymentInput


def _setup_code(request: Request, store: SetupStore, *, finishing: bool = False) -> str:
    supplied = request.headers.get("X-Setup-Code", "")
    launch_help = "Откройте install.html из папки проекта."
    if store.state.exists() != finishing:
        raise HTTPException(404, "Мастер установки закрыт.")
    if len(supplied) != 43:
        raise HTTPException(403, launch_help)
    try:
        code = store.secret.read_text()
    except FileNotFoundError:
        raise HTTPException(403, launch_help) from None
    if not hmac.compare_digest(supplied.encode(), code.encode()):
        raise HTTPException(403, launch_help)
    return code


def _handle_errors(app: FastAPI) -> None:
    @app.exception_handler(InstallationError)
    async def invalid_setup(_request: Request, error: InstallationError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=422, headers=_HEADERS)

    @app.exception_handler(SQLAlchemyError)
    @app.exception_handler(TimeoutError)
    async def unavailable(_request: Request, _error: Exception) -> JSONResponse:
        return JSONResponse(
            {"detail": "PostgreSQL не ответил. Проверьте подключение и повторите шаг."},
            status_code=503,
            headers=_HEADERS,
        )


def build_installer(
    store: SetupStore,
    directory: Path,
    start_local: Callable[[], Awaitable[None]] | None = None,
    *,
    browser_access: str | None = None,
    hosted: DatabaseSetupStore | None = None,
) -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(_DIRECTORY / "templates"))
    _handle_errors(app)
    frame_headers = dict(_HEADERS)
    if browser_access is not None:
        frame_headers["Content-Security-Policy"] = frame_headers["Content-Security-Policy"].replace(
            "frame-ancestors 'none'", "frame-ancestors file:"
        )

    def authorize_start(request: Request) -> str:
        if hosted is not None:
            raise HTTPException(404, "Мастер установки закрыт.")
        return _setup_code(request, store)

    async def hosted_pending() -> InstalledConfiguration:
        assert hosted is not None and browser_access is not None
        configuration = await hosted.read()
        if not configuration.browser_setup_pending or configuration.identity != uuid5(
            NAMESPACE_URL, browser_access
        ):
            raise HTTPException(404, "Мастер установки закрыт.")
        return configuration

    def authorize_browser(request: Request) -> None:
        supplied = request.headers.get("X-Setup-Code", "")
        if browser_access is None or not hmac.compare_digest(
            supplied.encode(), browser_access.encode()
        ):
            raise HTTPException(403, "Проверьте параметры запуска в панели хостинга.")

    if browser_access is not None:
        cors = {
            **_HEADERS,
            "Access-Control-Allow-Origin": "null",
            "Access-Control-Allow-Methods": "POST",
            "Access-Control-Allow-Headers": "X-Setup-Code",
            "Vary": "Origin",
        }

        @app.options("/setup/browser")
        async def browser_preflight(request: Request) -> Response:
            if request.headers.get("origin") != "null":
                raise HTTPException(403)
            return Response(status_code=204, headers=cors)

        @app.post("/setup/browser")
        async def browser_stage(request: Request) -> JSONResponse:
            if request.headers.get("origin") != "null":
                raise HTTPException(403)
            try:
                authorize_browser(request)
                if hosted is not None:
                    await hosted_pending()
                    path = "/setup/finish"
                else:
                    finishing = store.state.exists()
                    _setup_code(request, store, finishing=finishing)
                    path = "/setup/finish" if finishing else "/setup"
            except HTTPException as error:
                return JSONResponse(
                    {"detail": error.detail}, status_code=error.status_code, headers=cors
                )
            return JSONResponse({"path": path}, headers=cors)

    @app.get("/")
    async def start() -> RedirectResponse:
        return RedirectResponse("/setup/finish" if store.state.exists() else "/setup")

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "installing"}

    @app.get("/readyz")
    async def readiness() -> JSONResponse:
        return JSONResponse({"status": "not_ready"}, status_code=503)

    @app.get("/setup")
    async def page(request: Request) -> Response:
        if hosted is not None:
            raise HTTPException(404)
        if store.state.exists():
            return RedirectResponse("/setup/finish")
        return templates.TemplateResponse(
            request,
            "setup.html",
            {
                "title": "Установка",
                "component_groups": GROUPS,
                "version": version("aelev-media-engine"),
            },
            headers=frame_headers,
        )

    @app.get("/setup/assets/{name}")
    async def asset(name: str) -> FileResponse:
        if name not in {"setup.js", "setup_access.js", "setup_links.js", "manage.css"}:
            raise HTTPException(404)
        return FileResponse(_ASSET_DIRECTORY / name, headers=_HEADERS)

    @app.post("/setup/check/access")
    async def access(request: Request) -> dict[str, bool]:
        authorize_start(request)
        return {"ok": True}

    @app.post("/setup/check/database")
    async def database(request: Request) -> dict[str, bool]:
        authorize_start(request)
        data = await read_json_request(
            request, DatabaseInput, invalid_detail="Проверьте поля базы."
        )
        await check_database(await resolve_database(data), create_schema_objects=True)
        return {"ok": True}

    @app.post("/setup/check/model")
    async def model(request: Request) -> dict[str, bool]:
        authorize_start(request)
        data = await read_json_request(request, ModelInput, invalid_detail="Проверьте поля модели.")
        await check_model(data)
        return {"ok": True}

    @app.post("/setup/check/deployment")
    async def deployment(request: Request) -> dict[str, bool]:
        authorize_start(request)
        data = await read_json_request(
            request, DeploymentInput, invalid_detail="Проверьте публичный адрес приложения."
        )
        await confirm_web_address(_wizard_origin(data))
        return {"ok": True}

    @app.post("/setup/check/worker")
    async def worker(request: Request) -> dict[str, bool]:
        authorize_start(request)
        data = await read_json_request(
            request, WorkerCheck, invalid_detail="Проверьте поля планировщика."
        )
        origin = _wizard_origin(data.deployment)
        _check_worker(data.worker, origin, wizard=True)
        if data.worker.mode == "external":
            await confirm_web_address(origin)
        return {"ok": True}

    @app.post("/setup/models")
    async def models(request: Request) -> dict[str, list[dict[str, object]]]:
        authorize_start(request)
        data = await read_json_request(
            request, ModelConnection, invalid_detail="Проверьте подключение к поставщику модели."
        )
        return await model_options(data)

    @app.post("/setup/check/storage")
    async def storage(request: Request) -> dict[str, bool]:
        authorize_start(request)
        data = await read_json_request(
            request, ImageStorageSettings, invalid_detail="Проверьте поля S3."
        )
        await check_storage(data, read_write=True)
        return {"ok": True}

    @app.post("/setup/check/bot")
    async def bot(request: Request) -> dict[str, str]:
        authorize_start(request)
        data = await read_json_request(
            request, BotInput, invalid_detail="Укажите токен бота и публичный HTTPS-адрес."
        )
        origin = _wizard_origin(data.deployment)
        await confirm_web_address(origin)
        return {"username": await prepare_bot(data.token, origin)}

    @app.post("/setup/check/components")
    async def components(request: Request) -> dict[str, bool]:
        authorize_start(request)
        data = await read_json_request(
            request, ComponentsInput, invalid_detail="Проверьте настройки почты."
        )
        origin = _wizard_origin(data.deployment)
        mailer = _check_components(component_environment(data.components, origin))
        if mailer:
            await confirm_web_address(mailer.origin)
            await check_mail_connection(mailer)
        return {"ok": True}

    @app.post("/setup/complete")
    async def complete(request: Request) -> dict[str, bool]:
        code = authorize_start(request)
        data = await read_json_request(
            request, InstallationInput, invalid_detail="Проверьте поля установки и пароль."
        )
        token = data.components.get(BOT_TOKEN)
        if token is None or not token.get_secret_value().strip():
            raise InstallationError("Укажите токен бота редакции Telegram.")
        origin = _wizard_origin(data.deployment)
        worker = data.worker
        if worker.mode == "external" and worker.tick_secret is None:
            worker = worker.model_copy(update={"tick_secret": SecretStr(secrets.token_urlsafe(32))})
        _check_worker(worker, origin, wizard=True)
        cloud = data.deployment.kind == "render"
        try:
            with store.locked():
                authorize_start(request)
                await confirm_web_address(origin)
                username = await prepare_bot(token, origin)
                url = await resolve_database(data.database)
                await check_storage(data.storage, read_write=True)
                model = await check_model(data.model)
                identity = uuid5(NAMESPACE_URL, code)
                components = dict(data.components)
                components[BOT_NAME] = SecretStr(username)
                if components.get(BOT_SECRET) is None:
                    components[BOT_SECRET] = SecretStr(secrets.token_urlsafe(32))
                configuration = InstalledConfiguration(
                    identity=identity,
                    browser_setup_pending=cloud and browser_access is not None,
                    owner_login=data.login.lower(),
                    database_kind=data.database.kind,
                    database_url=url,
                    deployment=data.deployment,
                    worker=worker,
                    model=model,
                    storage=data.storage,
                    storage_provider=data.storage_provider,
                    components=components,
                )
                _check_components(configuration.runtime_values())
                await initialize_database(
                    url, identity, data.login, data.password, directory=directory
                )
                if cloud:
                    destination = DatabaseSetupStore(
                        configuration.database_settings(), store.ensure_key()
                    )
                    try:
                        if not await destination.update(configuration, 0):
                            configuration = await destination.read()
                    finally:
                        await destination.close()
                    store.mark_handoff()
                store.save(configuration, keep_code=True)
        except BlockingIOError:
            raise HTTPException(409, "Установка уже выполняется.") from None
        return {"ok": True, "verify": True}

    async def pending(request: Request) -> InstalledConfiguration:
        if hosted is not None:
            authorize_browser(request)
            return await hosted_pending()
        _setup_code(request, store, finishing=True)
        configuration = store.load()
        assert configuration is not None
        return configuration

    @app.get("/setup/finish")
    async def finish_page(request: Request) -> HTMLResponse:
        configuration = await hosted_pending() if hosted is not None else store.load()
        if configuration is None:
            raise HTTPException(404)
        return templates.TemplateResponse(
            request,
            "setup_finish.html",
            {
                "configuration": configuration,
                "finished": hosted is None and not store.secret.exists(),
                "hosting_configured": hosted is not None,
                "browser_setup": browser_access is not None,
            },
            headers=frame_headers,
        )

    @app.get("/setup/finish/assets/{name}")
    async def finish_asset(name: str) -> FileResponse:
        if name == "worker.mjs":
            return FileResponse(
                directory / "deploy/cloudflare/worker.mjs",
                media_type="text/javascript",
                headers=_HEADERS,
            )
        if name not in {"setup_finish.js", "setup_access.js", "setup_links.js", "manage.css"}:
            raise HTTPException(404)
        return FileResponse(_ASSET_DIRECTORY / name, headers=_HEADERS)

    @app.post("/setup/finish/access")
    async def finish_access(request: Request) -> dict[str, bool]:
        await pending(request)
        return {"ok": True}

    @app.post("/setup/finish/parameters")
    async def parameters(request: Request) -> JSONResponse:
        config = await pending(request)
        cloud_parameters = {}
        if config.deployment.kind == "render" and hosted is None:
            cloud_parameters = {
                "AELEV_MEDIA_DATABASE_URL": config.database_url.get_secret_value(),
            }
            if browser_access is None:
                cloud_parameters[INSTALLATION_KEY] = store.key.read_text()
        worker_parameters = {}
        if config.worker.tick_secret is not None:
            worker_parameters = {
                "AELEV_MEDIA_TICK_URL": f"{config.deployment.public_url}/internal/tick",
                "AELEV_MEDIA_TICK_SECRET": config.worker.tick_secret.get_secret_value(),
            }
        return JSONResponse(
            {"render": cloud_parameters, "worker": worker_parameters}, headers=_HEADERS
        )

    @app.post("/setup/finish/status")
    async def status(request: Request) -> dict[str, bool]:
        config = await pending(request)
        if hosted is not None or store.verified.exists():
            return {"app_ready": True, **await installation_checks(config)}
        origin = config.deployment.public_url
        public_origin = origin if origin and origin.startswith("https://") else None
        if public_origin:
            await confirm_deployment(public_origin, store.key.read_bytes())
        else:
            await check_database(config.database_url, identity=config.identity)
        checks = await installation_checks(config)
        if not public_origin and start_local is not None:
            await start_local()
        store.mark_verified()
        return {"app_ready": True, **checks}

    @app.post("/setup/finish/bot")
    async def finish_bot(request: Request) -> JSONResponse:
        config = await pending(request)
        if hosted is None and not store.verified.exists():
            raise InstallationError("Сначала дождитесь запуска приложения.")
        engine = create_engine(config.database_settings())
        try:
            with store.locked():
                async with create_sessions(engine).begin() as session:
                    invitation = await attach_bot(config, session)
        except BlockingIOError:
            raise HTTPException(409, "Подключение бота уже выполняется.") from None
        finally:
            await engine.dispose()
        return JSONResponse({"invitation": invitation}, headers=_HEADERS)

    @app.post("/setup/finish/complete")
    async def finish_installation(request: Request) -> dict[str, str]:
        config = await pending(request)
        if (hosted is None and not store.verified.exists()) or not all(
            (await installation_checks(config)).values()
        ):
            raise InstallationError("Дождитесь проверки обработки задач и подключения бота.")
        if hosted is not None:
            completed = config.model_copy(
                update={"version": config.version + 1, "browser_setup_pending": False}
            )
            if not await hosted.update(completed, config.version):
                raise HTTPException(409, "Настройки изменились. Нажмите «Далее» ещё раз.")
        else:
            store.secret.unlink(missing_ok=True)
        return {"url": (config.deployment.public_url or "") + "/manage/login"}

    return app


def _view(settings: Settings, config: InstalledConfiguration | None) -> dict[str, object]:
    editable = config is not None
    config = config or configuration_from_environment(settings, UUID(int=0))
    url = make_url(config.database_url.get_secret_value())
    roles = installation_ai_settings(config).development
    return {
        "editable": editable,
        "version": config.version if editable else None,
        "database": {
            "kind": config.database_kind,
            "host": url.host,
            "port": url.port or 5432,
            "database": url.database,
            "username": url.username,
            "tls": url.query.get("sslmode", "require"),
        },
        "deployment": config.deployment.model_dump(mode="json"),
        "worker": {
            "mode": config.worker.mode,
            "provider": config.worker.provider,
            "interval": config.worker.interval,
            "secret_saved": config.worker.tick_secret is not None,
            "settings_url": config.worker.settings_url,
        },
        "model": {
            "provider": config.model.provider,
            "model": config.model.model,
            "development": roles.model_dump() if config.model.provider != "disabled" else None,
            "efforts": {
                name: reasoning_options(name)
                for name in (
                    config.model.model,
                    roles.editor_model,
                    roles.writer_model,
                    roles.reviewer_model,
                )
                if config.model.provider == "openai" and reasoning_options(name)
            },
            "api_base": config.model.api_base,
            "chat_format": config.model.chat_format,
            "search_url": config.model.search_url,
            "monthly_budget_usd": config.model.monthly_budget_usd,
            "input_price": config.model.input_price,
            "output_price": config.model.output_price,
            "key_saved": config.model.api_key is not None,
        },
        "storage": config.storage.model_dump(exclude={"access_key", "secret_key"})
        if config.storage
        else None,
        "storage_provider": config.storage_provider,
        "components": component_view(config.components),
    }


def build_settings_router(
    sessions: async_sessionmaker[AsyncSession], settings: Settings, store: SettingsStore | None
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/settings", tags=["settings"])

    @router.get("/installation", summary="Прочитать настройки установки")
    async def read(request: Request, bearer: BearerCredentials) -> dict[str, object]:
        async with sessions.begin() as session:
            _, principal = await require_api_session(
                session, request, bearer, mutation=False, now=utc_now()
            )
            if not permits(principal, Action.MANAGE_SETTINGS):
                raise HTTPException(403, "Для изменения установки нужны права администратора.")
        return _view(settings, await store.read() if store else None)

    @router.post(
        "/installation/models",
        summary="Загрузить модели поставщика",
        openapi_extra=json_request_body(ModelConnection),
    )
    async def models(
        request: Request, bearer: BearerCredentials
    ) -> dict[str, list[dict[str, object]]]:
        async with sessions.begin() as session:
            _, principal = await require_api_session(
                session, request, bearer, mutation=True, now=utc_now()
            )
            if not permits(principal, Action.MANAGE_SETTINGS):
                raise HTTPException(403, "Для изменения установки нужны права администратора.")
        data = await read_json_request(
            request, ModelConnection, invalid_detail="Проверьте подключение к поставщику модели."
        )
        saved = await store.read() if store else None
        if saved:
            data = with_saved_model_key(data, saved.model)
        try:
            return await model_options(data)
        except InstallationError as error:
            raise HTTPException(422, str(error)) from None

    @router.put(
        "/installation",
        summary="Проверить и сохранить настройки установки",
        openapi_extra=json_request_body(SettingsUpdate),
    )
    async def save(request: Request, bearer: BearerCredentials) -> dict[str, object]:
        async with sessions.begin() as session:
            _, principal = await require_api_session(
                session, request, bearer, mutation=True, now=utc_now()
            )
            if not permits(principal, Action.MANAGE_SETTINGS):
                raise HTTPException(403, "Для изменения установки нужны права администратора.")
        data = await read_json_request(
            request, SettingsUpdate, invalid_detail="Проверьте настройки."
        )
        try:
            if store is None:
                raise HTTPException(409, "Эта установка загружает параметры из окружения.")
            current = await store.read()
            if current is None or current.version != data.version:
                raise HTTPException(409, "Настройки изменились. Откройте страницу снова.")
            worker = data.worker or current.worker
            worker = worker.model_copy(
                update={"tick_secret": worker.tick_secret or current.worker.tick_secret}
            )
            model = with_saved_model_key(data.model or current.model, current.model)
            if (
                "development" not in model.model_fields_set
                and model.provider == current.model.provider
                and model.endpoint() == current.model.endpoint()
                and current.model.development is not None
            ):
                model = model.model_copy(update={"development": current.model.development})
            if (
                model.provider == current.model.provider
                and model.endpoint() == current.model.endpoint()
                and model.model == current.model.model
                and model.input_price is None
                and model.output_price is None
            ):
                model = model.model_copy(
                    update={
                        "input_price": current.model.input_price,
                        "output_price": current.model.output_price,
                    }
                )
            _check_worker(worker, data.deployment.public_url)
            if data.deployment.kind == "render" and not data.deployment.public_url:
                raise InstallationError("Укажите публичный адрес веб-сервиса Render.")
            url = current.database_url
            if data.database is not None:
                url = await resolve_database(data.database)
                await check_database(url, identity=current.identity)
            if model != current.model:
                model = await check_model(model)
            storage = data.storage if "storage" in data.model_fields_set else current.storage
            if storage != current.storage:
                await check_storage(storage, read_write=True)
            changed = current.model_copy(
                update={
                    "version": current.version + 1,
                    "database_kind": data.database.kind if data.database else current.database_kind,
                    "database_url": url,
                    "deployment": data.deployment,
                    "worker": worker,
                    "model": model,
                    "keep_task_models": current.keep_task_models
                    and model.model == current.model.model
                    and model.provider == current.model.provider
                    and model.endpoint() == current.model.endpoint(),
                    "storage": storage,
                    "storage_provider": data.storage_provider
                    if "storage_provider" in data.model_fields_set
                    else current.storage_provider,
                    "components": {**current.components, **data.components},
                }
            )
            origin = changed.deployment.public_url
            moved = origin != current.deployment.public_url
            if moved and origin and origin.startswith("https://"):
                await confirm_web_address(origin)
            token = changed.components.get(BOT_TOKEN)
            token_changed = token != current.components.get(BOT_TOKEN)
            activate = None
            if token_changed and not token:
                raise InstallationError("Укажите токен бота редакции.")
            if token and (
                moved
                or token_changed
                or any(
                    changed.components.get(k) != current.components.get(k)
                    for k in (BOT_NAME, BOT_SECRET)
                )
            ):
                origin = _wizard_origin(changed.deployment)
                username = await prepare_bot(
                    token, origin, None if token_changed else current.deployment.public_url
                )
                webhook_secret = changed.components.get(BOT_SECRET)
                if not webhook_secret or (token_changed and BOT_SECRET not in data.components):
                    webhook_secret = SecretStr(secrets.token_urlsafe(32))
                changed.components.update(
                    {BOT_NAME: SecretStr(username), BOT_SECRET: webhook_secret}
                )
                activate = partial(register_editorial_bot, token, webhook_secret, origin)
            smtp_host = "AELEV_MEDIA_SMTP_HOST"
            smtp_password = "AELEV_MEDIA_SMTP_PASSWORD"
            if (
                changed.components.get(smtp_host) != current.components.get(smtp_host)
                and changed.components.get(smtp_password)
                and smtp_password not in data.components
            ):
                raise InstallationError("Для нового сервера SMTP введите его пароль.")
            mailer = _check_components(changed.runtime_values())
            if mailer and any(
                key.startswith("AELEV_MEDIA_SMTP_") or key == "AELEV_MEDIA_EMAIL_FROM"
                for key in data.components
            ):
                await check_mail_connection(mailer)
            if not await store.update(changed, data.version, activate=activate):
                raise HTTPException(409, "Настройки изменились. Откройте страницу снова.")
        except InstallationError as error:
            raise HTTPException(422, str(error)) from None
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) == "42501":
                raise HTTPException(
                    503,
                    "Разрешите роли PostgreSQL обновлять поля configuration и version "
                    "таблицы installation_bindings.",
                ) from None
            raise HTTPException(503, "Не удалось сохранить настройки в PostgreSQL.") from None
        except BlockingIOError:
            raise HTTPException(409, "Сохранение настроек уже выполняется.") from None
        return _view(changed.database_settings(), changed)

    return router
