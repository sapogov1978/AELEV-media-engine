"""Точка входа для установленного приложения и мастера первого запуска."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi import FastAPI
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import Receive, Scope, Send

from aelev_media_engine.app import create_app
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.runtime_environment import runtime_overrides
from aelev_media_engine.setup_config import SetupStore, configured_store
from aelev_media_engine.setup_state import (
    INSTALLATION_KEY,
    DatabaseSetupStore,
    SettingsStore,
    browser_setup_access,
    database_store_from_environment,
)
from aelev_media_engine.setup_web import build_installer, installation_ai_settings


@dataclass
class _Runtime:
    version: int
    app: FastAPI
    lifecycle: AsyncExitStack
    environment: dict[str, str]
    requests: int = 0


class _Site:
    def __init__(
        self, store: SettingsStore, directory: Path, installation_key: bytes | None = None
    ) -> None:
        self.store = store
        self.installation_key = installation_key
        self.browser_access = browser_setup_access(installation_key) if installation_key else None
        self.installer: FastAPI | None
        if isinstance(store, SetupStore):
            self.installer = build_installer(
                store, directory, self.start_local, browser_access=self.browser_access
            )
        else:
            self.installer = (
                build_installer(
                    configured_store() or SetupStore(Path.home() / ".media-engine"),
                    directory,
                    browser_access=self.browser_access,
                    hosted=store,
                )
                if self.browser_access
                else None
            )
        self.runtime: _Runtime | None = None
        self.lock = asyncio.Lock()

    async def start_local(self) -> None:
        runtime = await self.acquire()
        if runtime is not None:
            await self.release(runtime)

    async def acquire(self) -> _Runtime | None:
        async with self.lock:
            config = await self.store.read()
            if config is None:
                return None
            if isinstance(self.store, SetupStore) and self.store.handoff.exists():
                return None
            current = self.runtime
            if current is None or current.version != config.version:
                environment = self.store.credential_environment() | config.runtime_values()
                with runtime_overrides(environment):
                    inbound = InboundSettings.from_environment().model_copy(
                        update={
                            "tick_secret": config.worker.tick_secret
                            if config.worker.mode == "external"
                            else None
                        }
                    )
                    app = create_app(
                        config.database_settings(),
                        inbound_settings=inbound,
                        openai_settings=installation_ai_settings(config),
                        installation_store=self.store,
                        worker_interval=config.worker.interval
                        if config.worker.mode == "local"
                        else None,
                        image_storage_settings=config.storage,
                    )
                    lifecycle = AsyncExitStack()
                    await lifecycle.enter_async_context(app.router.lifespan_context(app))
                self.runtime = _Runtime(config.version, app, lifecycle, environment, 1)
                if current is not None and current.requests == 0:
                    await current.lifecycle.aclose()
                return self.runtime
            current.requests += 1
            return current

    async def release(self, runtime: _Runtime) -> None:
        async with self.lock:
            runtime.requests -= 1
            if runtime is not self.runtime and runtime.requests == 0:
                await runtime.lifecycle.aclose()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            self.installer is not None
            and self.browser_access is not None
            and scope["type"] == "http"
            and (scope["path"] == "/setup" or scope["path"].startswith("/setup/"))
        ):
            await self.installer(scope, receive, send)
            return
        if (
            self.installer is not None
            and isinstance(self.store, SetupStore)
            and self.store.secret.exists()
            and scope["type"] == "http"
            and scope["path"].startswith("/setup/finish")
        ):
            await self.installer(scope, receive, send)
            return
        runtime: _Runtime | None
        if scope["type"] == "http" and scope["path"] in {"/healthz", "/readyz"} and self.runtime:
            # A liveness probe must not wake PostgreSQL to reload the configuration.
            runtime = self.runtime
            runtime.requests += 1
        else:
            runtime = await self.acquire()
        if runtime is None:
            assert self.installer is not None
            await self.installer(scope, receive, send)
            return
        try:
            if scope["type"] == "http" and scope["path"] == "/":
                await RedirectResponse("/manage")(scope, receive, send)
            else:
                with runtime_overrides(runtime.environment):
                    await runtime.app(scope, receive, send)
        finally:
            await self.release(runtime)

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI) -> AsyncIterator[None]:
        if isinstance(self.store, SetupStore) and self.store.load() is None:
            with self.store.locked():
                self.store.code(self.browser_access)
                if self.installation_key:
                    self.store.ensure_key(self.installation_key)
        else:
            runtime = await self.acquire()
            if runtime is not None:
                await self.release(runtime)
        try:
            yield
        finally:
            if self.runtime is not None:
                await self.runtime.lifecycle.aclose()
            if isinstance(self.store, DatabaseSetupStore):
                await self.store.close()


def create_site() -> FastAPI:
    key = os.environ.get(INSTALLATION_KEY, "").encode() or None
    if key is not None:
        Fernet(key)
    database_store = database_store_from_environment()
    local_store = configured_store() if database_store is None else None
    if (
        database_store is None
        and os.environ.get("AELEV_MEDIA_DATABASE_URL")
        and (local_store is None or not local_store.state.exists())
    ):
        return create_app()
    if database_store is None and key is None and os.environ.get("RENDER") == "true":
        pending = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

        @pending.get("/healthz")
        async def waiting() -> dict[str, str]:
            return {"status": "awaiting_configuration"}

        @pending.get("/")
        @pending.get("/readyz")
        async def configuration_required() -> JSONResponse:
            return JSONResponse({"status": "awaiting_configuration"}, status_code=503)

        return pending
    site = _Site(
        database_store or local_store or SetupStore(Path.home() / ".media-engine"), Path.cwd(), key
    )
    gateway = FastAPI(lifespan=site.lifespan, openapi_url=None, docs_url=None, redoc_url=None)
    gateway.mount("/", site)
    return gateway
