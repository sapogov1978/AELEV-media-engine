"""Общие настройки и формат копии PostgreSQL."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from datetime import date
from hashlib import sha256
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryFile
from typing import TYPE_CHECKING, BinaryIO

import boto3
import psycopg
from botocore.config import Config
from botocore.exceptions import ClientError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from psycopg.conninfo import conninfo_to_dict
from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from aelev_media_engine.editorial.image_storage import ImageStorageSettings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import HeadObjectOutputTypeDef

_MAGIC = b"AELEV-PG-1\x00"
_NONCE_SIZE = 12
_TAG_SIZE = 16
_BLOCK = 1024 * 1024
_MANIFEST_LIMIT = 16 * _BLOCK
_DB_PARAMETERS = {
    "host",
    "port",
    "dbname",
    "user",
    "password",
    "sslmode",
    "sslrootcert",
    "channel_binding",
}
_SCHEMA = r"^[a-zA-Z_][a-zA-Z_0-9]{0,62}$"
_DIGEST = r"^[0-9a-f]{64}$"


class BackupError(ValueError):
    pass


class Attachment(BaseModel):
    key: str = Field(pattern=r"^editorial-images/[0-9a-f-]{36}/[0-9a-f]{64}$")
    sha256: str = Field(pattern=_DIGEST)
    size: int = Field(ge=1, le=5 * _BLOCK)


class Manifest(BaseModel):
    source: str = Field(pattern=_DIGEST)
    database_schema: str = Field(pattern=_SCHEMA)
    snapshot_at: AwareDatetime
    revision: str = Field(min_length=1, max_length=128)
    attachments: list[Attachment]


def database_parameters(value: str) -> dict[str, str]:
    try:
        parsed = {
            key: str(item) for key, item in conninfo_to_dict(value).items() if item is not None
        }
    except psycopg.ProgrammingError:
        raise BackupError("Укажите URL прямого подключения к PostgreSQL") from None
    if (
        not {"host", "dbname", "user"} <= parsed.keys()
        or set(parsed) - _DB_PARAMETERS
        or any(
            not item or "," in item or "/" in item for item in (parsed["host"], parsed["dbname"])
        )
        or parsed["host"].split(".", 1)[0].endswith("-pooler")
    ):
        raise BackupError("Укажите один прямой адрес и имя базы PostgreSQL")
    return parsed


def database_fingerprint(parameters: Mapping[str, str]) -> str:
    host = parameters["host"].lower().rstrip(".")
    if host == "localhost":
        host = "127.0.0.1"
    location = (host, int(parameters.get("port", "5432")), parameters["dbname"])
    return sha256(json.dumps(location).encode()).hexdigest()


def pg_environment(parameters: Mapping[str, str]) -> dict[str, str]:
    names = {"user": "PGUSER", "dbname": "PGDATABASE"}
    # Клиент наследует только эти параметры подключения.
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "PGCONNECT_TIMEOUT": "10",
        **{names.get(key, "PG" + key.upper()): value for key, value in parameters.items()},
    }


def postgres_command(
    command: str,
    arguments: Sequence[str],
    *,
    parameters: Mapping[str, str] | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> None:
    environment = pg_environment(parameters or {})
    version = subprocess.run(
        [command, "--version"],
        capture_output=True,
        env=environment,
        check=True,
        timeout=10,
    )
    if not re.search(rb"\(PostgreSQL\) 18(?:\.|\s|$)", version.stdout):
        raise BackupError(f"Установите {command} из PostgreSQL 18")
    subprocess.run(
        [command, *arguments],
        stdin=stdin if stdin is not None else subprocess.DEVNULL,
        stdout=stdout if stdout is not None else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=environment,
        check=True,
        timeout=1800,
    )


def storage_settings(prefix: str) -> ImageStorageSettings:
    fields = ("endpoint", "region", "bucket", "access_key", "secret_key")
    return ImageStorageSettings.model_validate(
        {field: os.environ.get(f"{prefix}_{field.upper()}") for field in fields}
    )


def storage_client(settings: ImageStorageSettings) -> S3Client:
    return boto3.client(
        "s3",
        endpoint_url=settings.endpoint,
        region_name=settings.region,
        aws_access_key_id=settings.access_key.get_secret_value(),
        aws_secret_access_key=settings.secret_key.get_secret_value(),
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=8,
            read_timeout=90,
            retries={"total_max_attempts": 2},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            proxies={},
        ),
    )


def backup_object(day: date) -> str:
    return f"postgres/v1/{day.isoformat()}.aeb"


def object_head(client: S3Client, bucket: str, key: str) -> HeadObjectOutputTypeDef | None:
    try:
        return client.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise


def backup_key() -> bytes:
    try:
        key = base64.b64decode(os.environ.get("AELEV_MEDIA_BACKUP_KEY_B64", ""), validate=True)
    except ValueError:
        raise BackupError("Проверьте AELEV_MEDIA_BACKUP_KEY_B64") from None
    if len(key) != 32:
        raise BackupError("Ключ копии должен содержать 32 байта в Base64")
    return key


def seal(dump: Path, encrypted: Path, manifest: Manifest, key: bytes) -> None:
    manifest_bytes = manifest.model_dump_json().encode()
    if len(manifest_bytes) > _MANIFEST_LIMIT:
        raise BackupError("Манифест копии превышает лимит формата")
    nonce = os.urandom(_NONCE_SIZE)
    header = _MAGIC + nonce
    cipher = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(header)
    with dump.open("rb") as archive, encrypted.open("wb") as output:
        output.write(header)
        output.write(cipher.update(len(manifest_bytes).to_bytes(4, "big") + manifest_bytes))
        while block := archive.read(_BLOCK):
            output.write(cipher.update(block))
        output.write(cipher.finalize())
        output.write(cipher.tag)


def unseal(encrypted: Path, dump: Path | None, key: bytes) -> Manifest:
    header_size = len(_MAGIC) + _NONCE_SIZE
    remaining = encrypted.stat().st_size - header_size - _TAG_SIZE
    parent = dump.parent if dump is not None else encrypted.parent
    with encrypted.open("rb") as source, TemporaryFile(dir=parent) as archive:
        header = source.read(header_size)
        if not header.startswith(_MAGIC) or remaining <= 4:
            raise BackupError("Неизвестный формат копии")
        source.seek(-_TAG_SIZE, os.SEEK_END)
        tag = source.read(_TAG_SIZE)
        source.seek(header_size)
        cipher = Cipher(algorithms.AES(key), modes.GCM(header[len(_MAGIC) :], tag)).decryptor()
        cipher.authenticate_additional_data(header)
        while remaining:
            block = source.read(min(_BLOCK, remaining))
            if not block:
                raise BackupError("Копия прочитана не полностью")
            archive.write(cipher.update(block))
            remaining -= len(block)
        try:
            archive.write(cipher.finalize())
        except InvalidTag:
            raise BackupError("Копия повреждена или ключ не совпадает") from None
        archive.seek(0)
        length = int.from_bytes(archive.read(4), "big")
        if not 0 < length <= _MANIFEST_LIMIT:
            raise BackupError("Некорректный размер манифеста")
        try:
            manifest = Manifest.model_validate_json(archive.read(length))
        except ValidationError:
            raise BackupError("Некорректный манифест копии") from None
        if dump is not None:
            # Удаляем манифест перед передачей архива pg_restore.
            with dump.open("wb") as output:
                copyfileobj(archive, output, _BLOCK)
    return manifest
