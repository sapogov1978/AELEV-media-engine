import asyncio
import os
from collections.abc import Mapping
from typing import Protocol, Self, runtime_checkable
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class ImageStorageUnavailable(RuntimeError):
    pass


class ImageStorage(Protocol):
    async def put(self, key: str, content: bytes, media_type: str) -> None: ...

    async def get(self, key: str, size: int) -> bytes: ...


@runtime_checkable
class TemporaryImageAccess(Protocol):
    async def signed_read_url(self, key: str) -> str: ...


class ImageStorageSettings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    endpoint: str
    region: str = Field(min_length=1, max_length=40)
    bucket: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
    access_key: SecretStr = Field(min_length=1)
    secret_key: SecretStr = Field(min_length=1)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        parsed = urlsplit(value)
        _ = parsed.port
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or any(char.isspace() or ord(char) < 32 for char in value)
            or "\\" in value
        ):
            raise ValueError("Укажите HTTPS-адрес хранилища без параметров доступа")
        return value

    @classmethod
    def from_environment(cls, env: Mapping[str, str] | None = None) -> Self | None:
        env = os.environ if env is None else env
        values = {
            field: value
            for field in ("endpoint", "region", "bucket", "access_key", "secret_key")
            if (value := env.get(f"AELEV_MEDIA_IMAGE_S3_{field.upper()}"))
        }
        return cls.model_validate(values) if values else None


class S3ImageStorage:
    def __init__(self, settings: ImageStorageSettings) -> None:
        self._bucket = settings.bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=settings.endpoint,
            region_name=settings.region,
            aws_access_key_id=settings.access_key.get_secret_value(),
            aws_secret_access_key=settings.secret_key.get_secret_value(),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=2,
                read_timeout=4,
                retries={"total_max_attempts": 1},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                proxies={},
            ),
        )

    async def check_bucket(self) -> None:
        try:
            await asyncio.to_thread(self._client.head_bucket, Bucket=self._bucket)
        except (BotoCoreError, ClientError, OSError):
            raise ImageStorageUnavailable("Не удалось открыть бакет S3") from None

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        try:
            await asyncio.to_thread(
                self._client.put_object,
                Bucket=self._bucket,
                Key=key,
                Body=content,
                ContentType=media_type,
                CacheControl="private, no-store",
            )
        except (BotoCoreError, ClientError, OSError):
            raise ImageStorageUnavailable("Не удалось сохранить изображение") from None

    def _read(self, key: str, size: int) -> bytes:
        response = self._client.get_object(Bucket=self._bucket, Key=key)
        body = response["Body"]
        try:
            if response.get("ContentLength") != size:
                raise ImageStorageUnavailable("Размер изображения не совпал с записью")
            content = body.read(size + 1)
            if len(content) != size:
                raise ImageStorageUnavailable("Изображение прочитано не полностью")
            return content
        finally:
            body.close()

    async def get(self, key: str, size: int) -> bytes:
        try:
            return await asyncio.to_thread(self._read, key, size)
        except (BotoCoreError, ClientError, OSError):
            raise ImageStorageUnavailable("Не удалось прочитать изображение") from None

    async def signed_read_url(self, key: str) -> str:
        try:
            return await asyncio.to_thread(
                self._client.generate_presigned_url,
                "get_object",
                Params={"Bucket": self._bucket, "Key": key},
                ExpiresIn=900,
            )
        except (BotoCoreError, ClientError, OSError):
            raise ImageStorageUnavailable(
                "Не удалось открыть временный доступ к изображению"
            ) from None

    async def delete(self, key: str) -> None:
        try:
            await asyncio.to_thread(self._client.delete_object, Bucket=self._bucket, Key=key)
        except (BotoCoreError, ClientError, OSError):
            raise ImageStorageUnavailable("Не удалось удалить проверочный файл") from None

    def close(self) -> None:
        self._client.close()
