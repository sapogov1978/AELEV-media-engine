"""Проверить копию или восстановить её в отдельную локальную базу."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from contextlib import closing
from datetime import UTC, date
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from psycopg import sql
from psycopg.conninfo import make_conninfo

from tools.backup_common import (
    BackupError,
    Manifest,
    backup_key,
    backup_object,
    database_fingerprint,
    database_parameters,
    postgres_command,
    storage_client,
    storage_settings,
    unseal,
)

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

_EMPTY_DATABASE = """
SELECT pg_advisory_xact_lock(41638190631);
DO $check$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_namespace
        WHERE nspname NOT IN ('public', 'information_schema') AND nspname !~ '^pg_'
        UNION ALL SELECT 1 FROM pg_class WHERE relnamespace = to_regnamespace('public')
        UNION ALL SELECT 1 FROM pg_proc WHERE pronamespace = to_regnamespace('public')
        UNION ALL SELECT 1 FROM pg_type WHERE typnamespace = to_regnamespace('public')
    ) THEN
        RAISE EXCEPTION 'Для восстановления нужна пустая база';
    END IF;
END
$check$;
"""
_PAUSE = """
DO $pause$
BEGIN
    IF (SELECT array_agg(version_num) FROM {schema}.alembic_version)
        IS DISTINCT FROM ARRAY[{revision}]::varchar[] THEN
        RAISE EXCEPTION 'Ревизия базы отличается от манифеста';
    END IF;
    UPDATE {schema}.publication_delivery_control SET paused = TRUE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'В базе отсутствует общая пауза выпуска';
    END IF;
END
$pause$;
"""


def _loopback_address(host: str) -> str:
    try:
        address = ip_address(host)
        if address.is_loopback:
            return str(address)
    except ValueError:
        pass
    raise BackupError("Для восстановления укажите числовой адрес loopback отдельной базы")


def local_target(value: str) -> dict[str, str]:
    parameters = database_parameters(value)
    parameters["host"] = _loopback_address(parameters["host"])
    return parameters


def fetch_backup(client: S3Client, bucket: str, day: date, encrypted: Path) -> None:
    response = client.get_object(Bucket=bucket, Key=backup_object(day))
    with closing(response["Body"]) as body, encrypted.open("wb") as output:
        copyfileobj(body, output, 1024 * 1024)
    if encrypted.stat().st_size != response["ContentLength"]:
        raise BackupError("Копия прочитана не полностью")


def verify_attachments(manifest: Manifest) -> None:
    if not manifest.attachments:
        return
    settings = storage_settings("AELEV_MEDIA_RESTORE_IMAGE_S3")
    with closing(storage_client(settings)) as client:
        for attachment in manifest.attachments:
            response = client.get_object(Bucket=settings.bucket, Key=attachment.key)
            with closing(response["Body"]) as body:
                if response["ContentLength"] != attachment.size:
                    raise BackupError("Размер вложения отличается от манифеста")
                content = body.read(attachment.size + 1)
            if len(content) != attachment.size or sha256(content).hexdigest() != attachment.sha256:
                raise BackupError("Контрольная сумма вложения отличается от манифеста")


def restore_database(dump: Path, manifest: Manifest, parameters: dict[str, str]) -> None:
    hostaddr = _loopback_address(parameters["host"])
    if database_fingerprint(parameters) == manifest.source:
        raise BackupError("Источник и база восстановления совпадают")
    conninfo = make_conninfo(**parameters, hostaddr=hostaddr, connect_timeout=10, options="")
    with psycopg.connect(conninfo) as connection:
        if connection.info.server_version // 10_000 != 18:
            raise BackupError("Для восстановления нужна PostgreSQL 18")
    verify_attachments(manifest)
    commands_path = dump.with_name("restore.sql")
    pause = sql.SQL(_PAUSE).format(
        schema=sql.Identifier(manifest.database_schema),
        revision=sql.Literal(manifest.revision),
    )
    with commands_path.open("w+b") as commands, dump.open("rb") as archive:
        commands.write(_EMPTY_DATABASE.encode())
        commands.flush()
        postgres_command(
            "pg_restore",
            ("--no-owner", "--no-privileges", "--no-tablespaces", "--file=-"),
            stdin=archive,
            stdout=commands,
        )
        commands.seek(0, os.SEEK_END)
        commands.write(pause.as_string().encode())
        commands.seek(0)
        postgres_command(
            "psql",
            (
                "--no-psqlrc",
                "--no-password",
                "--single-transaction",
                "--set=ON_ERROR_STOP=1",
                "--file=-",
            ),
            parameters=parameters,
            stdin=commands,
        )


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.restore")
    parser.add_argument("action", choices=("verify", "apply"))
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    arguments = parser.parse_args()
    started = monotonic()
    try:
        target = (
            local_target(os.environ.get("AELEV_MEDIA_RESTORE_DATABASE_URL", ""))
            if arguments.action == "apply"
            else None
        )
        key = backup_key()
        settings = storage_settings("AELEV_MEDIA_BACKUP_S3")
        with (
            TemporaryDirectory(prefix="aelev-restore-") as directory,
            closing(storage_client(settings)) as client,
        ):
            encrypted = Path(directory) / "encrypted.aeb"
            dump = Path(directory) / "archive.dump"
            fetch_backup(client, settings.bucket, arguments.day, encrypted)
            manifest = unseal(encrypted, dump, key)
            snapshot_at = manifest.snapshot_at.astimezone(UTC)
            if snapshot_at.date() != arguments.day:
                raise BackupError("Дата снимка отличается от даты копии")
            if target is None:
                with dump.open("rb") as archive:
                    postgres_command("pg_restore", ("--list",), stdin=archive)
            else:
                restore_database(dump, manifest, target)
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
    print(
        json.dumps(
            {
                "state": "verified" if target is None else "restored",
                "day": arguments.day.isoformat(),
                "snapshot_at": snapshot_at.isoformat(),
                "revision": manifest.revision,
                "attachments": len(manifest.attachments),
                "elapsed_seconds": round(monotonic() - started, 3),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
