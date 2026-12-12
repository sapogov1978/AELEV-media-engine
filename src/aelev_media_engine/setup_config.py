"""Параметры установки и их локальное хранилище."""

from __future__ import annotations

import base64
import fcntl
import json
import os
import secrets
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from hmac import digest
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from aelev_media_engine.ai.settings import (
    HOSTED_ENDPOINTS,
    USD,
    DevelopmentModels,
    HostedProvider,
    ModelName,
    provider_url,
)
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.image_storage import ImageStorageSettings
from aelev_media_engine.operations.backup_key import archive_key_from_installation_key
from aelev_media_engine.security.api import LoginName, Password
from aelev_media_engine.setup_components import Values, stored_components, valid_components

type SettingsCheck = Callable[[], Awaitable[None]]
type HostName = Annotated[str, Field(pattern=r"^[A-Za-z0-9.:\[\]_-]{1,253}$")]
type Token = Annotated[SecretStr, Field(min_length=32, max_length=512)]
type DatabaseKind = Literal["postgresql", "neon"]
type WorkerMode = Literal["local", "external", "process"]
type StorageProvider = Literal["neon", "s3"]


class SetupInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class NeonConnection(SetupInput):
    api_key: Annotated[SecretStr, Field(min_length=16, max_length=512)]
    project_id: Annotated[str, Field(pattern=r"^[a-z0-9-]{1,96}$")]
    branch_id: Annotated[str, Field(pattern=r"^[a-z0-9-]{1,96}$")] | None = None


class DatabaseInput(SetupInput):
    kind: DatabaseKind
    url: Annotated[SecretStr, Field(max_length=4096)] | None = None
    host: HostName | None = None
    port: Annotated[int, Field(ge=1, le=65535)] = 5432
    database: Annotated[str, Field(min_length=1, max_length=63)] | None = None
    username: Annotated[str, Field(min_length=1, max_length=63)] | None = None
    password: Annotated[SecretStr, Field(min_length=1, max_length=1024)] | None = None
    tls: Literal["require", "verify-full", "disable"] = "require"
    neon: NeonConnection | None = None


class DeploymentInput(SetupInput):
    kind: Literal["self_hosted", "render"]
    public_url: Annotated[str, Field(max_length=1024)] | None = None

    @field_validator("public_url")
    @classmethod
    def validate_origin(cls, value: str | None) -> str | None:
        if not value:
            return None
        url = urlsplit(value)
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path not in ("", "/")
            or url.scheme not in ("https", "http")
            or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))
        ):
            raise ValueError("Укажите адрес HTTPS без пути")
        _ = url.port
        return value.rstrip("/")


class WorkerInput(SetupInput):
    mode: WorkerMode = "local"
    provider: Literal["cloudflare", "scheduler"] | None = None
    interval: Annotated[int, Field(ge=10, le=900)] = 30
    tick_secret: Token | None = None
    settings_url: Annotated[str, Field(max_length=1024)] | None = None

    @field_validator("settings_url")
    @classmethod
    def validate_settings_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or any(character.isspace() or ord(character) < 32 for character in value)
            or "\\" in value
        ):
            raise ValueError("Укажите ссылку на настройки планировщика")
        _ = url.port
        return value

    @model_validator(mode="after")
    def check_provider(self) -> WorkerInput:
        if self.provider is not None and self.mode != "external":
            raise ValueError("Поставщик задаётся для внешнего планировщика")
        if self.settings_url is not None and self.provider != "scheduler":
            raise ValueError("Ссылка задаётся для другого планировщика")
        return self


class ModelConnection(SetupInput):
    provider: HostedProvider | Literal["openai", "gemini", "ollama", "compatible", "disabled"]
    api_base: str | None = None
    api_key: Annotated[SecretStr, Field(min_length=1, max_length=4096)] | None = None

    @field_validator("api_base")
    @classmethod
    def validate_provider_url(cls, value: str | None) -> str | None:
        return provider_url(value) if value else None

    def endpoint(self) -> str | None:
        if self.provider in HOSTED_ENDPOINTS:
            return HOSTED_ENDPOINTS[self.provider]
        if self.provider in ("openai", "disabled"):
            return None
        return self.api_base or {
            "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
            "ollama": "http://ollama:11434/v1",
        }.get(self.provider)


class ModelInput(ModelConnection):
    model: ModelName = "gpt-4.1-mini"
    development: DevelopmentModels | None = None
    chat_format: Literal["json_object", "json_schema"] | None = None
    search_url: str | None = None
    monthly_budget_usd: USD = Decimal(0)
    input_price: USD | None = None
    output_price: USD | None = None

    @field_validator("search_url")
    @classmethod
    def validate_search_url(cls, value: str | None) -> str | None:
        return provider_url(value) if value else None

    @model_validator(mode="after")
    def require_model(self) -> ModelInput:
        if self.development is not None:
            if self.provider == "disabled":
                raise ValueError("Сначала подключите поставщика модели")
            self.development.check_efforts(openai=self.provider == "openai")
        if self.provider != "disabled" and "model" not in self.model_fields_set:
            raise ValueError("Выберите модель.")
        return self


class InstallationInput(SetupInput):
    database: DatabaseInput
    deployment: DeploymentInput
    worker: WorkerInput
    model: ModelInput
    storage: ImageStorageSettings
    storage_provider: StorageProvider = "neon"
    components: Values = Field(default_factory=dict)
    login: LoginName
    password: Password

    _validate_components = field_validator("components")(valid_components)


class ComponentsInput(SetupInput):
    deployment: DeploymentInput
    database: DatabaseInput | None = None
    components: Values

    _validate_components = field_validator("components")(valid_components)


class SettingsUpdate(SetupInput):
    version: Annotated[int, Field(ge=1)]
    database: DatabaseInput | None = None
    deployment: DeploymentInput
    worker: WorkerInput | None = None
    model: ModelInput | None = None
    storage: ImageStorageSettings | SkipJsonSchema[None] = None
    storage_provider: StorageProvider = "neon"
    components: Values = Field(default_factory=dict)

    _validate_components = field_validator("components")(valid_components)

    @field_validator("storage")
    @classmethod
    def require_storage_on_change(cls, value: ImageStorageSettings | None) -> ImageStorageSettings:
        if value is None:
            raise ValueError("Укажите подключение к S3.")
        return value


class InstalledConfiguration(SetupInput):
    identity: UUID
    version: int = 1
    browser_setup_pending: bool = False
    environment_installation: bool = False
    keep_task_models: bool = False
    owner_login: LoginName | None = None
    database_kind: DatabaseKind
    database_url: SecretStr
    deployment: DeploymentInput
    worker: WorkerInput
    model: ModelInput
    storage: ImageStorageSettings | None = None
    storage_provider: StorageProvider = "neon"
    components: Values = Field(default_factory=dict)

    _validate_components = field_validator("components")(stored_components)

    def database_settings(self) -> Settings:
        if self.environment_installation:
            return Settings.from_environment().model_copy(
                update={"database_url": self.database_url}
            )
        return Settings(database_url=self.database_url)

    def runtime_values(self) -> dict[str, str]:
        result = component_environment(self.components, self.deployment.public_url)
        result["AELEV_MEDIA_DATABASE_URL"] = self.database_url.get_secret_value()
        if not result.get("AELEV_MEDIA_BACKUP_KEY_B64"):
            result.pop("AELEV_MEDIA_BACKUP_KEY_B64", None)
        if self.storage:
            result.update(
                {
                    "AELEV_MEDIA_IMAGE_S3_ENDPOINT": self.storage.endpoint,
                    "AELEV_MEDIA_IMAGE_S3_REGION": self.storage.region,
                    "AELEV_MEDIA_IMAGE_S3_BUCKET": self.storage.bucket,
                    "AELEV_MEDIA_IMAGE_S3_ACCESS_KEY": self.storage.access_key.get_secret_value(),
                    "AELEV_MEDIA_IMAGE_S3_SECRET_KEY": self.storage.secret_key.get_secret_value(),
                }
            )
        return result


def component_environment(components: Values, public_url: str | None) -> dict[str, str]:
    result = {key: value.get_secret_value() if value else "" for key, value in components.items()}
    result["AELEV_MEDIA_PUBLIC_URL"] = (
        public_url if public_url and public_url.startswith("https://") else ""
    )
    return result


def configured_store() -> SetupStore | None:
    directory = os.environ.get("AELEV_MEDIA_SETUP_DIR")
    store = SetupStore(Path(directory) if directory else Path.home() / ".media-engine")
    return store if directory or store.state.exists() else None


class SetupStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.state = directory / "installation.enc"
        self.secret = directory / "setup-code"
        self.key = directory / "installation.key"
        self.handoff = directory / "deployment-handoff"
        self.verified = directory / "deployment-verified"

    def _check_directory(self) -> None:
        info = self.directory.stat()
        if self.directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Каталог настроек должен принадлежать процессу и иметь права 0700")

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        self._check_directory()
        descriptor = os.open(
            self.directory / "installation.lock",
            os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR,
            0o600,
        )
        with os.fdopen(descriptor, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def _replace(self, path: Path, value: bytes) -> None:
        descriptor, name = tempfile.mkstemp(dir=self.directory)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(value)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, path)
            descriptor = os.open(self.directory, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            Path(name).unlink(missing_ok=True)

    def code(self, access: str | None = None) -> str:
        if self.state.exists():
            raise RuntimeError("Установка уже завершена")
        if not self.secret.exists() or (access is not None and self.secret.read_text() != access):
            self._replace(self.secret, (access or secrets.token_urlsafe(32)).encode())
        return self.secret.read_text()

    def browser_path(self) -> str:
        with self.locked():
            if not self.state.exists():
                return f"/setup#{self.code()}"
            if self.secret.exists():
                return f"/setup/finish#{self.secret.read_text()}"
            return "/setup/finish" if self.handoff.exists() else "/manage/login"

    def load(self) -> InstalledConfiguration | None:
        try:
            self._check_directory()
            payload = self.state.read_bytes()
        except FileNotFoundError:
            return None
        try:
            return decode_configuration(payload, self.key.read_bytes())
        except (OSError, ValueError, InvalidToken) as error:
            raise RuntimeError("Не удалось прочитать настройки установки") from error

    def ensure_key(self, key: bytes | None = None) -> bytes:
        if not self.key.exists() or (key is not None and self.key.read_bytes() != key):
            self._replace(self.key, key or Fernet.generate_key())
        return self.key.read_bytes()

    def save(self, configuration: InstalledConfiguration, *, keep_code: bool = False) -> None:
        self._replace(self.state, encode_configuration(configuration, self.ensure_key()))
        if not keep_code:
            self.secret.unlink(missing_ok=True)

    def mark_handoff(self) -> None:
        self._replace(self.handoff, b"render")

    def mark_verified(self) -> None:
        self._replace(self.verified, b"verified")

    async def read(self) -> InstalledConfiguration | None:
        return self.load()

    async def update(
        self,
        configuration: InstalledConfiguration,
        version: int,
        *,
        activate: SettingsCheck | None = None,
    ) -> bool:
        try:
            with self.locked():
                current = self.load()
                if current is None or current.version != version:
                    return False
                if activate is not None:
                    await activate()
                self.save(configuration, keep_code=True)
        except BlockingIOError:
            return False
        return True

    def credential_environment(self) -> dict[str, str]:
        return credential_environment(self.key.read_bytes())


def encode_configuration(configuration: InstalledConfiguration, key: bytes) -> bytes:
    content = configuration.model_dump(mode="json")
    content["database_url"] = configuration.database_url.get_secret_value()
    if configuration.model.api_key is not None:
        content["model"]["api_key"] = configuration.model.api_key.get_secret_value()
    if configuration.worker.tick_secret is not None:
        content["worker"]["tick_secret"] = configuration.worker.tick_secret.get_secret_value()
    if configuration.storage is not None:
        content["storage"]["access_key"] = configuration.storage.access_key.get_secret_value()
        content["storage"]["secret_key"] = configuration.storage.secret_key.get_secret_value()
    content["components"] = {
        name: value.get_secret_value() if value else None
        for name, value in configuration.components.items()
    }
    return Fernet(key).encrypt(json.dumps(content).encode())


def decode_configuration(payload: bytes, key: bytes) -> InstalledConfiguration:
    return InstalledConfiguration.model_validate_json(Fernet(key).decrypt(payload))


def credential_environment(key: bytes) -> dict[str, str]:
    backup = os.environ.get("AELEV_MEDIA_BACKUP_KEY_B64") or archive_key_from_installation_key(key)
    if "AELEV_MEDIA_CREDENTIAL_KEYS_JSON" in os.environ:
        return {"AELEV_MEDIA_BACKUP_KEY_B64": backup}
    master = base64.urlsafe_b64decode(key)
    encoded = base64.b64encode(digest(master, b"credential-vault", "sha256")).decode()
    return {
        "AELEV_MEDIA_BACKUP_KEY_B64": backup,
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON": json.dumps({"installation": encoded}),
        "AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY": "installation",
    }
