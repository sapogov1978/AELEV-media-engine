"""Настройки облачной установки в PostgreSQL."""

import asyncio
import base64
import hmac
import os
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr
from sqlalchemy import inspect, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from aelev_media_engine.ai.settings import OpenAISettings, hosted_provider
from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine
from aelev_media_engine.editorial.image_storage import ImageStorageSettings
from aelev_media_engine.setup_components import FIELDS
from aelev_media_engine.setup_config import (
    DeploymentInput,
    InstalledConfiguration,
    ModelInput,
    SettingsCheck,
    SetupStore,
    WorkerInput,
    configured_store,
    credential_environment,
    decode_configuration,
    encode_configuration,
)
from aelev_media_engine.setup_db import InstallationBinding

INSTALLATION_KEY = "AELEV_MEDIA_INSTALLATION_KEY"


def browser_setup_access(key: bytes) -> str:
    mac = hmac.digest(key, b"aelev browser setup v1", "sha256")
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def installation_proof(key: bytes, nonce: str, *, request: bool = False) -> str:
    purpose = "request" if request else "response"
    return hmac.digest(key, f"installation-probe:{purpose}:{nonce}".encode(), "sha256").hex()


def configuration_from_environment(settings: Settings, identity: UUID) -> InstalledConfiguration:
    ai = OpenAISettings.from_environment()
    storage = ImageStorageSettings.from_environment()
    tick = os.environ.get("AELEV_MEDIA_TICK_SECRET")
    origin = os.environ.get("AELEV_MEDIA_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    return InstalledConfiguration(
        identity=identity,
        environment_installation=True,
        keep_task_models=True,
        database_kind="neon"
        if (settings.sqlalchemy_url().host or "").endswith(".neon.tech")
        else "postgresql",
        database_url=settings.database_url,
        deployment=DeploymentInput(
            kind="render" if os.environ.get("RENDER") == "true" else "self_hosted",
            public_url=origin,
        ),
        worker=WorkerInput(mode="external", tick_secret=SecretStr(tick))
        if tick
        else WorkerInput(mode="process"),
        model=ModelInput(
            provider=hosted_provider(ai.api_base)
            or ("compatible" if ai.api_base else "openai" if ai.api_key else "disabled"),
            model=ai.translation_model,
            api_key=ai.api_key,
            api_base=ai.api_base,
            chat_format=ai.chat_format,
            search_url=ai.search_url,
            monthly_budget_usd=ai.monthly_budget_usd,
        ),
        storage=storage,
        storage_provider="neon"
        if storage and (urlsplit(storage.endpoint).hostname or "").endswith(".neon.tech")
        else "s3",
        components={name: SecretStr(value) for name in FIELDS if (value := os.environ.get(name))},
    )


async def has_saved_configuration(engine: AsyncEngine) -> bool:
    def has_column(connection: Connection) -> bool:
        schema = inspect(connection)
        return schema.has_table("installation_bindings") and any(
            column["name"] == "configuration"
            for column in schema.get_columns("installation_bindings")
        )

    async with engine.connect() as connection:
        if not await connection.run_sync(has_column):
            return False
        return bool(
            await connection.scalar(
                select(InstallationBinding.configuration.is_not(None)).where(
                    InstallationBinding.id == 1
                )
            )
        )


async def check_unencrypted_start(engine: AsyncEngine) -> None:
    if await has_saved_configuration(engine):
        raise RuntimeError("Для запуска восстановите постоянный ключ сохранённых настроек.")


class DatabaseSetupStore:
    def __init__(self, settings: Settings, key: bytes) -> None:
        Fernet(key)
        self.settings = settings
        self.engine = create_engine(settings)
        self.key = key

    async def migration_database(self) -> Settings:
        if await has_saved_configuration(self.engine):
            return (await self.read()).database_settings()
        return self.settings

    async def read(self) -> InstalledConfiguration:
        async with asyncio.timeout(10), self.engine.connect() as connection:
            row = (
                await connection.execute(
                    select(
                        InstallationBinding.identity,
                        InstallationBinding.configuration,
                        InstallationBinding.version,
                    ).where(InstallationBinding.id == 1)
                )
            ).one_or_none()
        if row is not None and row.configuration is None and row.version == 1:
            return configuration_from_environment(self.settings, row.identity)
        if row is None or row.configuration is None:
            raise RuntimeError("Мастер ещё не подготовил настройки в PostgreSQL.")
        try:
            configuration = decode_configuration(row.configuration, self.key)
        except InvalidToken:
            raise RuntimeError(
                "Для запуска восстановите постоянный ключ сохранённых настроек."
            ) from None
        if configuration.identity != row.identity or configuration.version != row.version:
            raise RuntimeError("Сохранённые настройки принадлежат другой установке.")
        return configuration

    async def update(
        self,
        configuration: InstalledConfiguration,
        version: int,
        *,
        activate: SettingsCheck | None = None,
    ) -> bool:
        payload = encode_configuration(configuration, self.key)
        async with self.engine.begin() as connection:
            updated = await connection.scalar(
                update(InstallationBinding)
                .where(
                    InstallationBinding.id == 1,
                    InstallationBinding.identity == configuration.identity,
                    InstallationBinding.version == version,
                )
                .values(configuration=payload, version=configuration.version)
                .returning(InstallationBinding.id)
            )
            if updated is not None and activate is not None:
                await activate()
        return updated is not None

    async def close(self) -> None:
        await self.engine.dispose()

    def credential_environment(self) -> dict[str, str]:
        return credential_environment(self.key)


def database_store_from_environment() -> DatabaseSetupStore | None:
    key = os.environ.get(INSTALLATION_KEY)
    if not os.environ.get("AELEV_MEDIA_DATABASE_URL"):
        return None
    if key:
        return DatabaseSetupStore(Settings.from_environment(), key.encode())
    local = configured_store()
    if local is not None and local.state.exists():
        return None
    backup_key = os.environ.get("AELEV_MEDIA_BACKUP_KEY_B64")
    if backup_key:
        raw = base64.b64decode(backup_key, altchars=b"-_", validate=True)
        if len(raw) != 32:
            raise ValueError("Проверьте ключ шифрования резервных копий.")
        derived = hmac.digest(raw, b"media-engine:environment-settings:v1", "sha256")
        return DatabaseSetupStore(Settings.from_environment(), base64.urlsafe_b64encode(derived))
    return None


type SettingsStore = SetupStore | DatabaseSetupStore
