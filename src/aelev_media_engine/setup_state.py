"""Настройки облачной установки в PostgreSQL."""

import asyncio
import base64
import hmac
import os

from cryptography.fernet import Fernet
from sqlalchemy import select, update

from aelev_media_engine.config import Settings
from aelev_media_engine.db import create_engine
from aelev_media_engine.setup_config import (
    InstalledConfiguration,
    SetupStore,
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


class DatabaseSetupStore:
    def __init__(self, settings: Settings, key: bytes) -> None:
        Fernet(key)
        self.engine = create_engine(settings)
        self.key = key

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
        if row is None or row.configuration is None:
            raise RuntimeError("Мастер ещё не подготовил настройки в PostgreSQL.")
        configuration = decode_configuration(row.configuration, self.key)
        if configuration.identity != row.identity or configuration.version != row.version:
            raise RuntimeError("Сохранённые настройки принадлежат другой установке.")
        return configuration

    async def update(self, configuration: InstalledConfiguration, version: int) -> bool:
        payload = encode_configuration(configuration, self.key)
        async with asyncio.timeout(10), self.engine.begin() as connection:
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
        return updated is not None

    async def close(self) -> None:
        await self.engine.dispose()

    def credential_environment(self) -> dict[str, str]:
        return credential_environment(self.key)


def database_store_from_environment() -> DatabaseSetupStore | None:
    key = os.environ.get(INSTALLATION_KEY)
    if key and os.environ.get("AELEV_MEDIA_DATABASE_URL"):
        return DatabaseSetupStore(Settings.from_environment(), key.encode())
    return None


type SettingsStore = SetupStore | DatabaseSetupStore
