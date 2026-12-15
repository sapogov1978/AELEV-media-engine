"""Создать или проверить ежедневную копию PostgreSQL."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from tools.backup_common import (
    Attachment,
    BackupError,
    Manifest,
    archive_path,
    backup_key,
    backup_object,
    copy_attachment,
    database_fingerprint,
    database_parameters,
    object_head,
    postgres_command,
    read_attachment,
    seal,
    shared_backup_storage,
    storage_client,
    storage_settings,
    unseal,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import HeadObjectOutputTypeDef

_FORMAT = "aelev-pg18-v1"
_CONDITIONAL_CONFLICT = frozenset(
    {"412", "PreconditionFailed", "409", "ConditionalRequestConflict"}
)


def _image_files(connection: psycopg.Connection, schema: str) -> list[tuple[str, str, int]]:
    cover = connection.execute(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = %s AND table_name = 'editorial_development_cover'",
        (schema,),
    ).fetchone()
    if cover:
        query = sql.SQL(
            "SELECT CASE WHEN shared_cover THEN 'development' ELSE draft_id::text END, "
            "sha256, size FROM {0}.editorial_draft_images "
            "UNION SELECT 'development', sha256, size FROM {0}.editorial_development_cover "
            "WHERE version > 0 ORDER BY 1, 2, 3"
        )
    else:
        query = sql.SQL(
            "SELECT DISTINCT draft_id::text, sha256, size "
            "FROM {0}.editorial_draft_images ORDER BY 1, 2, 3"
        )
    return connection.execute(query.format(sql.Identifier(schema))).fetchall()


def create_snapshot(parameters: dict[str, str], schema: str, dump: Path) -> Manifest:
    with psycopg.connect(make_conninfo(**parameters, connect_timeout=10, options="")) as connection:
        if connection.info.server_version // 10_000 != 18:
            raise BackupError("Для копии нужна PostgreSQL 18")
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        snapshot = connection.execute(
            "SELECT pg_export_snapshot(), transaction_timestamp()"
        ).fetchone()
        assert snapshot is not None
        snapshot_id, snapshot_at = snapshot
        revisions = connection.execute(
            sql.SQL("SELECT version_num FROM {}.alembic_version").format(sql.Identifier(schema))
        ).fetchall()
        if len(revisions) != 1:
            raise BackupError("В схеме нужна одна ревизия Alembic")
        images = _image_files(connection, schema)
        manifest = Manifest(
            source=database_fingerprint(parameters),
            database_schema=schema,
            snapshot_at=snapshot_at,
            revision=revisions[0][0],
            attachments=[
                Attachment(key=f"editorial-images/{draft_id}/{digest}", size=size, sha256=digest)
                for draft_id, digest, size in images
            ],
        )
        with dump.open("wb") as output:
            postgres_command(
                "pg_dump",
                (
                    "--no-password",
                    "--format=custom",
                    f'--schema="{schema}"',
                    f"--snapshot={snapshot_id}",
                ),
                parameters=parameters,
                stdout=output,
            )
    if not dump.stat().st_size:
        raise BackupError("Клиент PostgreSQL вернул пустой архив")
    return manifest


def describe_object(
    head: HeadObjectOutputTypeDef,
    day: date,
    *,
    source: str | None = None,
    schema: str | None = None,
) -> dict[str, str | int]:
    metadata = head.get("Metadata", {})
    if (
        metadata.get("format") != _FORMAT
        or not re.fullmatch(r"[0-9a-f]{64}", metadata.get("source", ""))
        or head.get("ContentLength", 0) < 40
        or (source is not None and metadata.get("source") != source)
        or (schema is not None and metadata.get("schema") != schema)
    ):
        raise BackupError("Объект за эти сутки относится к другой копии")
    try:
        snapshot_at = datetime.fromisoformat(metadata["snapshot"])
    except (KeyError, ValueError):
        raise BackupError("У объекта отсутствует время снимка") from None
    if snapshot_at.utcoffset() is None or snapshot_at.astimezone(UTC).date() != day:
        raise BackupError("Дата снимка отличается от даты копии")
    result: dict[str, str | int] = {
        "state": "exists",
        "day": day.isoformat(),
        "snapshot_at": snapshot_at.astimezone(UTC).isoformat(),
        "size": head["ContentLength"],
    }
    if "attachments" in metadata:
        count = metadata["attachments"]
        if not re.fullmatch(r"[1-9][0-9]{0,7}", count):
            raise BackupError("Некорректное число вложений копии")
        result["attachments"] = int(count)
    return result


def _store_address(endpoint: str, bucket: str) -> tuple[str, int, str]:
    url = urlsplit(endpoint)
    assert url.hostname is not None
    return url.hostname.rstrip("."), url.port or 443, bucket


def _copy_attachments(client: S3Client, bucket: str, attachments: list[Attachment]) -> None:
    if not attachments:
        return
    try:
        source = storage_settings("AELEV_MEDIA_IMAGE_S3")
    except ValidationError:
        raise BackupError("Для копирования вложений заполните AELEV_MEDIA_IMAGE_S3_*") from None
    if not shared_backup_storage() and _store_address(
        source.endpoint, source.bucket
    ) == _store_address(client.meta.endpoint_url, bucket):
        raise BackupError("Для копирования вложений выберите отдельный бакет")

    with closing(storage_client(source)) as source_client:
        for attachment in attachments:
            copy_attachment(
                attachment,
                source_client,
                source.bucket,
                attachment.key,
                client,
                bucket,
                archive_path(attachment.key),
            )


def _describe_existing_backup(
    client: S3Client,
    bucket: str,
    *,
    name: str,
    head: HeadObjectOutputTypeDef,
    day: date,
    location: str,
    schema: str,
    key: bytes,
) -> dict[str, str | int]:
    result = describe_object(head, day, source=location, schema=schema)
    with TemporaryDirectory(prefix="aelev-backup-check-") as directory:
        encrypted = Path(directory) / "encrypted.aeb"
        stored = client.get_object(Bucket=bucket, Key=name)
        with closing(stored["Body"]) as body, encrypted.open("wb") as output:
            copyfileobj(body, output, 1024 * 1024)
        if encrypted.stat().st_size != result["size"]:
            raise BackupError("Копия прочитана не полностью")
        manifest = unseal(encrypted, None, key)
    if (
        manifest.source != location
        or manifest.database_schema != schema
        or manifest.snapshot_at.astimezone(UTC).isoformat() != result["snapshot_at"]
        or len(manifest.attachments) != result.get("attachments", 0)
    ):
        raise BackupError("Манифест не совпадает с записью копии")
    for attachment in manifest.attachments:
        read_attachment(client, bucket, attachment, key=archive_path(attachment.key))
    return result


def create_backup(
    client: S3Client,
    bucket: str,
    *,
    parameters: dict[str, str],
    schema: str,
    key: bytes,
    day: date,
) -> dict[str, str | int]:
    location = database_fingerprint(parameters)
    name = backup_object(day)
    existing = object_head(client, bucket, name)
    if existing is not None:
        return _describe_existing_backup(
            client,
            bucket,
            name=name,
            head=existing,
            day=day,
            location=location,
            schema=schema,
            key=key,
        )
    with TemporaryDirectory(prefix="aelev-backup-") as directory:
        dump, encrypted = Path(directory) / "archive.dump", Path(directory) / "encrypted.aeb"
        manifest = create_snapshot(parameters, schema, dump)
        if manifest.snapshot_at.astimezone(UTC).date() != day:
            raise BackupError("Дата UTC изменилась до снимка. Повторите создание копии")
        seal(dump, encrypted, manifest, key)
        _copy_attachments(client, bucket, manifest.attachments)
        size = encrypted.stat().st_size
        metadata = {
            "format": _FORMAT,
            "source": location,
            "schema": schema,
            "snapshot": manifest.snapshot_at.astimezone(UTC).isoformat(),
        }
        if manifest.attachments:
            metadata["attachments"] = str(len(manifest.attachments))
        try:
            with encrypted.open("rb") as body:
                client.put_object(
                    Bucket=bucket,
                    Key=name,
                    Body=body,
                    ContentLength=size,
                    ContentType="application/octet-stream",
                    CacheControl="private, no-store",
                    IfNoneMatch="*",
                    Metadata=metadata,
                )
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code in _CONDITIONAL_CONFLICT:
                existing = object_head(client, bucket, name)
                if existing is not None:
                    return _describe_existing_backup(
                        client,
                        bucket,
                        name=name,
                        head=existing,
                        day=day,
                        location=location,
                        schema=schema,
                        key=key,
                    )
            raise
    result: dict[str, str | int] = {
        "state": "created",
        "day": day.isoformat(),
        "snapshot_at": manifest.snapshot_at.astimezone(UTC).isoformat(),
        "size": size,
    }
    if manifest.attachments:
        result["attachments"] = len(manifest.attachments)
    return result


def database_source() -> tuple[dict[str, str], str]:
    direct = os.environ.get("AELEV_MEDIA_BACKUP_DATABASE_URL")
    schema = os.environ.get("AELEV_MEDIA_BACKUP_SCHEMA")
    address = direct or os.environ.get("AELEV_MEDIA_DATABASE_URL")
    if not address:
        raise BackupError("Отсутствует подключение к базе приложения.")
    if direct and "://" not in direct:
        parameters = database_parameters(direct)
        schema = schema or "aelev_media"
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,62}", schema):
            raise BackupError("Проверьте имя схемы копии.")
        return parameters, schema
    try:
        url = make_url(address)
    except (ArgumentError, ValueError):
        raise BackupError("Проверьте адрес базы для копирования.") from None
    if url.drivername not in {"postgresql", "postgres", "postgresql+psycopg"}:
        raise BackupError("Для копирования нужна база PostgreSQL.")
    if not direct and url.host and url.host.endswith(".neon.tech"):
        endpoint, domain = url.host.split(".", 1)
        url = url.set(host=endpoint.removesuffix("-pooler") + "." + domain)
    options = url.query.get("options", "")
    if not isinstance(options, str) or (
        options
        and not re.fullmatch(r"-csearch_path=[A-Za-z_][A-Za-z_0-9]*(?:,pg_catalog)?", options)
    ):
        raise BackupError("Проверьте схему в строке подключения PostgreSQL.")
    url = url.set(drivername="postgresql").difference_update_query(["options"])
    parameters = database_parameters(url.render_as_string(hide_password=False))
    if not schema and direct and not options:
        schema = "aelev_media"
    if not schema:
        with psycopg.connect(
            make_conninfo(**parameters, connect_timeout=10, options=options)
        ) as connection:
            row = connection.execute("SELECT current_schema()").fetchone()
            schema = row[0] if row else None
    if not schema or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,62}", schema):
        raise BackupError("Проверьте имя схемы копии.")
    return parameters, schema


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.backup")
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", help="Создать копию за текущие сутки UTC")
    create.add_argument("--day", type=date.fromisoformat, help="Ожидаемая дата UTC")
    status = actions.add_parser("status", help="Проверить наличие копии за сутки UTC")
    status.add_argument("--day", type=date.fromisoformat)
    arguments = parser.parse_args()
    today = datetime.now(UTC).date()
    day = arguments.day or today
    try:
        if arguments.action == "create" and day != today:
            raise BackupError("Дата задачи отличается от текущей даты UTC")
        settings = storage_settings("AELEV_MEDIA_BACKUP_S3")
        with closing(storage_client(settings)) as client:
            if arguments.action == "status":
                head = object_head(client, settings.bucket, backup_object(day))
                if head is None:
                    print(json.dumps({"state": "missing", "day": day.isoformat()}))
                    return 1
                result = describe_object(head, day)
            else:
                parameters, schema = database_source()
                result = create_backup(
                    client,
                    settings.bucket,
                    parameters=parameters,
                    schema=schema,
                    key=backup_key(),
                    day=day,
                )
    except BackupError as error:
        print(
            json.dumps({"state": "error", "detail": str(error)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    except (
        BotoCoreError,
        ClientError,
        OSError,
        ValueError,
        psycopg.Error,
        subprocess.SubprocessError,
    ) as error:
        print(json.dumps({"state": "error", "error": type(error).__name__}), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
