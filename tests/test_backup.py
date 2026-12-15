import base64
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from mypy_boto3_s3 import S3Client

from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.image_storage import ImageStorageSettings

# Оператор запускает команды из корня проекта.
with pytest.MonkeyPatch.context() as tools_path:
    tools_path.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from tools import backup, restore
    from tools.backup_common import (
        Attachment,
        BackupError,
        Manifest,
        archive_path,
        backup_object,
        database_fingerprint,
        database_parameters,
        seal,
        unseal,
    )
    from tools.restore import local_target, restore_database

_KEY = bytes(range(32))
_SNAPSHOT = datetime(2026, 12, 5, 1, 10, tzinfo=UTC)
_DAY = _SNAPSHOT.date()
_PARAMETERS = {"host": "127.0.0.1", "dbname": "test_source", "user": "operator"}
_SCHEMA = "test_schema"
_MANIFEST = Manifest(
    source=database_fingerprint(_PARAMETERS),
    database_schema=_SCHEMA,
    snapshot_at=_SNAPSHOT,
    revision="0035_approval_without_routes",
    attachments=[],
)
_IMAGE = b"test image bytes"
_IMAGE_DIGEST = sha256(_IMAGE).hexdigest()
_ATTACHMENT = Attachment(
    key=f"editorial-images/99999999-9999-9999-9999-999999999999/{_IMAGE_DIGEST}",
    size=len(_IMAGE),
    sha256=_IMAGE_DIGEST,
)
_IMAGE_MANIFEST = _MANIFEST.model_copy(update={"attachments": [_ATTACHMENT]})


def _image_source(*, endpoint: str, bucket: str) -> ImageStorageSettings:
    return ImageStorageSettings.model_validate(
        {
            "endpoint": endpoint,
            "region": "eu-central-1",
            "bucket": bucket,
            "access_key": "test-access",
            "secret_key": "test-secret",
        }
    )


def _image_response(content: bytes = _IMAGE) -> dict[str, str | int | StreamingBody]:
    return {
        "ContentLength": len(content),
        "ContentType": "image/png",
        "Body": StreamingBody(BytesIO(content), len(content)),
    }


def _sealed_archive(tmp_path: Path, manifest: Manifest) -> bytes:
    dump, encrypted = tmp_path / "sample.dump", tmp_path / "sample.aeb"
    dump.write_bytes(b"test database archive")
    seal(dump, encrypted, manifest, _KEY)
    return encrypted.read_bytes()


def _archive_response(content: bytes) -> dict[str, int | StreamingBody]:
    return {"Body": StreamingBody(BytesIO(content), len(content)), "ContentLength": len(content)}


@pytest.fixture
def storage() -> Iterator[S3Client]:
    client = boto3.client(
        "s3",
        endpoint_url="https://storage.example.test",
        aws_access_key_id="test-access",
        aws_secret_access_key="test-secret",
        region_name="eu-central-1",
    )
    try:
        yield client
    finally:
        client.close()


def test_backup_authenticates_manifest_and_archive(tmp_path: Path) -> None:
    dump, sealed, restored = (tmp_path / name for name in ("dump", "sealed", "restored"))
    dump.write_bytes(b"test database archive" * 140_000)
    seal(dump, sealed, _MANIFEST, _KEY)
    assert b"test database archive" not in sealed.read_bytes()
    assert unseal(sealed, restored, _KEY) == _MANIFEST
    assert dump.read_bytes() == restored.read_bytes()
    restored.unlink()
    with pytest.raises(BackupError, match="ключ не совпадает"):
        unseal(sealed, restored, bytes(32))
    assert not restored.exists()
    with sealed.open("r+b") as stream:
        stream.seek(-20, 2)
        value = stream.read(1)
        stream.seek(-1, 1)
        stream.write(bytes([value[0] ^ 1]))
    with pytest.raises(BackupError, match="Копия повреждена"):
        unseal(sealed, restored, _KEY)
    assert not restored.exists()


@pytest.mark.parametrize("concurrent", [False, True], ids=["repeat", "conditional-conflict"])
def test_daily_backup_preserves_the_first_object(
    storage: S3Client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, concurrent: bool
) -> None:
    def snapshot(parameters: dict[str, str], schema: str, path: Path) -> Manifest:
        assert parameters == _PARAMETERS and schema == _SCHEMA
        path.write_bytes(b"test database archive")
        return _MANIFEST

    monkeypatch.setattr(backup, "create_snapshot", snapshot)
    request = {"Bucket": "test-copies", "Key": backup_object(_DAY)}
    metadata = {
        "format": "aelev-pg18-v1",
        "source": _MANIFEST.source,
        "schema": _SCHEMA,
        "snapshot": _SNAPSHOT.isoformat(),
    }
    expected_put = {
        **request,
        "Body": ANY,
        "ContentLength": ANY,
        "IfNoneMatch": "*",
        "ContentType": "application/octet-stream",
        "CacheControl": "private, no-store",
        "Metadata": metadata,
    }
    archive = _sealed_archive(tmp_path, _MANIFEST)
    head = {"Metadata": metadata, "ContentLength": len(archive)}
    with Stubber(storage) as stub:
        stub.add_client_error("head_object", "404", http_status_code=404, expected_params=request)
        if concurrent:
            stub.add_client_error(
                "put_object",
                "PreconditionFailed",
                http_status_code=412,
                expected_params=expected_put,
            )
            stub.add_response("head_object", head, request)
            stub.add_response("get_object", _archive_response(archive), request)
        else:
            stub.add_response("put_object", {}, expected_put)
        stub.add_response("head_object", head, request)
        stub.add_response("get_object", _archive_response(archive), request)
        first = backup.create_backup(
            storage, "test-copies", parameters=_PARAMETERS, schema=_SCHEMA, key=_KEY, day=_DAY
        )
        second = backup.create_backup(
            storage, "test-copies", parameters=_PARAMETERS, schema=_SCHEMA, key=_KEY, day=_DAY
        )
        assert first["state"] == ("exists" if concurrent else "created")
        assert second["state"] == "exists"
        assert first["day"] == second["day"] == _DAY.isoformat()
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("wrong_key", [False, True], ids=["corrupt-archive", "wrong-key"])
def test_backup_repeat_rejects_unauthenticated_archive_without_images(
    storage: S3Client, tmp_path: Path, wrong_key: bool
) -> None:
    archive = _sealed_archive(tmp_path, _MANIFEST)
    if not wrong_key:
        archive = archive[:-1] + bytes([archive[-1] ^ 1])
    request = {"Bucket": "test-copies", "Key": backup_object(_DAY)}
    head = {
        "Metadata": {
            "format": "aelev-pg18-v1",
            "source": _MANIFEST.source,
            "schema": _SCHEMA,
            "snapshot": _SNAPSHOT.isoformat(),
        },
        "ContentLength": len(archive),
    }
    with Stubber(storage) as stub:
        stub.add_response("head_object", head, request)
        stub.add_response("get_object", _archive_response(archive), request)
        with pytest.raises(BackupError, match="Копия повреждена или ключ не совпадает"):
            backup.create_backup(
                storage,
                "test-copies",
                parameters=_PARAMETERS,
                schema=_SCHEMA,
                key=bytes(32) if wrong_key else _KEY,
                day=_DAY,
            )
        stub.assert_no_pending_responses()


def test_backup_create_rejects_stale_day_before_storage_access(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unexpected_storage(_prefix: str) -> None:
        pytest.fail("Команда не должна обращаться к хранилищу")

    monkeypatch.setattr(sys, "argv", ["backup", "create", "--day", "2000-02-03"])
    monkeypatch.setattr(backup, "storage_settings", unexpected_storage)
    assert backup.main() == 2
    assert "Дата задачи отличается от текущей даты UTC" in capsys.readouterr().err


@pytest.mark.parametrize("concurrent", [False, True], ids=["first-copy", "conditional-conflict"])
@pytest.mark.parametrize("shared", [False, True], ids=["dedicated", "automatic"])
def test_backup_copies_images_before_committing_archive(
    storage: S3Client, monkeypatch: pytest.MonkeyPatch, concurrent: bool, shared: bool
) -> None:
    source = _image_source(endpoint="https://images.example.test", bucket="source-images")
    if shared:
        source = _image_source(endpoint=storage.meta.endpoint_url, bucket="test-copies")
        monkeypatch.setenv("AELEV_MEDIA_IMAGE_S3_BUCKET", source.bucket)
        monkeypatch.delenv("AELEV_MEDIA_BACKUP_S3_BUCKET", raising=False)
        monkeypatch.delenv("AELEV_MEDIA_BACKUP_KEY_B64", raising=False)
        monkeypatch.setenv("AELEV_MEDIA_INSTALLATION_KEY", base64.urlsafe_b64encode(_KEY).decode())
        assert archive_path(_ATTACHMENT.key).startswith("backups/")
    monkeypatch.setattr(backup, "storage_settings", lambda _prefix: source)
    monkeypatch.setattr(backup, "storage_client", lambda _settings: storage)

    def snapshot(_parameters: dict[str, str], _schema: str, path: Path) -> Manifest:
        path.write_bytes(b"test database archive")
        return _IMAGE_MANIFEST

    monkeypatch.setattr(backup, "create_snapshot", snapshot)
    request = {"Bucket": "test-copies", "Key": backup_object(_DAY)}
    target = {"Bucket": "test-copies", "Key": archive_path(_ATTACHMENT.key)}
    image_put = {
        **target,
        "Body": _IMAGE,
        "ContentLength": len(_IMAGE),
        "ContentType": "image/png",
        "CacheControl": "private, no-store",
        "IfNoneMatch": "*",
    }
    with Stubber(storage) as stub:
        stub.add_client_error("head_object", "404", http_status_code=404, expected_params=request)
        stub.add_client_error(
            "get_object", "NoSuchKey", http_status_code=404, expected_params=target
        )
        stub.add_response(
            "get_object", _image_response(), {"Bucket": source.bucket, "Key": _ATTACHMENT.key}
        )
        if concurrent:
            stub.add_client_error(
                "put_object", "PreconditionFailed", http_status_code=412, expected_params=image_put
            )
            stub.add_response("get_object", _image_response(), target)
        else:
            stub.add_response("put_object", {}, image_put)
        stub.add_response(
            "put_object",
            {},
            {
                **request,
                "Body": ANY,
                "ContentLength": ANY,
                "ContentType": "application/octet-stream",
                "CacheControl": "private, no-store",
                "IfNoneMatch": "*",
                "Metadata": {
                    "format": "aelev-pg18-v1",
                    "schema": _SCHEMA,
                    "source": _IMAGE_MANIFEST.source,
                    "snapshot": _SNAPSHOT.isoformat(),
                    "attachments": "1",
                },
            },
        )
        result = backup.create_backup(
            storage, "test-copies", parameters=_PARAMETERS, schema=_SCHEMA, key=_KEY, day=_DAY
        )
        assert result["state"] == "created" and result["attachments"] == 1
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("corrupt", [False, True], ids=["verified-bytes", "corrupt-bytes"])
def test_backup_repeat_authenticates_manifest_and_copied_image(
    storage: S3Client, tmp_path: Path, corrupt: bool
) -> None:
    archive = _sealed_archive(tmp_path, _IMAGE_MANIFEST)
    request = {"Bucket": "test-copies", "Key": backup_object(_DAY)}
    with Stubber(storage) as stub:
        stub.add_response(
            "head_object",
            {
                "Metadata": {
                    "format": "aelev-pg18-v1",
                    "schema": _SCHEMA,
                    "source": _IMAGE_MANIFEST.source,
                    "snapshot": _SNAPSHOT.isoformat(),
                    "attachments": "1",
                },
                "ContentLength": len(archive),
            },
            request,
        )
        stub.add_response("get_object", _archive_response(archive), request)
        stub.add_response(
            "get_object",
            _image_response(b"x" * len(_IMAGE) if corrupt else _IMAGE),
            {"Bucket": "test-copies", "Key": _ATTACHMENT.key},
        )
        if corrupt:
            with pytest.raises(BackupError, match="Контрольная сумма вложения"):
                backup.create_backup(
                    storage,
                    "test-copies",
                    parameters=_PARAMETERS,
                    schema=_SCHEMA,
                    key=_KEY,
                    day=_DAY,
                )
        else:
            result = backup.create_backup(
                storage, "test-copies", parameters=_PARAMETERS, schema=_SCHEMA, key=_KEY, day=_DAY
            )
            assert result["state"] == "exists" and result["attachments"] == 1
        stub.assert_no_pending_responses()


def test_backup_requires_configured_source_and_separate_bucket(
    storage: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    for part in ("ENDPOINT", "REGION", "BUCKET", "ACCESS_KEY", "SECRET_KEY"):
        monkeypatch.delenv(f"AELEV_MEDIA_IMAGE_S3_{part}", raising=False)
    with pytest.raises(BackupError, match="AELEV_MEDIA_IMAGE_S3"):
        backup._copy_attachments(storage, "test-copies", [_ATTACHMENT])

    same = _image_source(endpoint="https://STORAGE.example.test:443/", bucket="test-copies")
    monkeypatch.setattr(backup, "storage_settings", lambda _prefix: same)
    with pytest.raises(BackupError, match="отдельный бакет"):
        backup._copy_attachments(storage, "test-copies", [_ATTACHMENT])


@pytest.mark.parametrize("missing", [False, True], ids=["corrupt", "missing"])
def test_backup_stops_before_archive_when_source_image_fails(
    storage: S3Client, monkeypatch: pytest.MonkeyPatch, missing: bool
) -> None:
    source = _image_source(endpoint="https://images.example.test", bucket="source-images")
    monkeypatch.setattr(backup, "storage_settings", lambda _prefix: source)
    monkeypatch.setattr(backup, "storage_client", lambda _settings: storage)

    def snapshot(_parameters: dict[str, str], _schema: str, path: Path) -> Manifest:
        path.write_bytes(b"test database archive")
        return _IMAGE_MANIFEST

    monkeypatch.setattr(backup, "create_snapshot", snapshot)
    source_request = {"Bucket": source.bucket, "Key": _ATTACHMENT.key}
    with Stubber(storage) as stub:
        stub.add_client_error(
            "head_object",
            "404",
            http_status_code=404,
            expected_params={"Bucket": "test-copies", "Key": backup_object(_DAY)},
        )
        stub.add_client_error(
            "get_object",
            "NoSuchKey",
            http_status_code=404,
            expected_params={"Bucket": "test-copies", "Key": _ATTACHMENT.key},
        )
        if missing:
            stub.add_client_error(
                "get_object", "NoSuchKey", http_status_code=404, expected_params=source_request
            )
        else:
            stub.add_response("get_object", _image_response(b"x" * len(_IMAGE)), source_request)
        with pytest.raises(BackupError, match="Не удалось прочитать|Контрольная сумма"):
            backup.create_backup(
                storage, "test-copies", parameters=_PARAMETERS, schema=_SCHEMA, key=_KEY, day=_DAY
            )
        stub.assert_no_pending_responses()


def test_restore_rejects_remote_same_source_and_extra_connection_parameters(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="loopback"):
        local_target("postgresql://operator@production.example.test/live")
    with pytest.raises(BackupError, match="прямой адрес"):
        local_target("postgresql://operator@127.0.0.1/restore?hostaddr=192.0.2.1")
    with pytest.raises(BackupError, match="прямой адрес"):
        database_parameters("postgresql://operator@pg-pooler.example.test/live")
    target = local_target("postgresql://operator@127.0.0.1/test_source")
    with pytest.raises(BackupError, match="совпадают"):
        restore_database(tmp_path / "unused", _MANIFEST, target)


def test_restore_checks_attachment_bytes_before_writing(
    storage: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    digest = sha256(b"correct").hexdigest()
    attachment = Attachment(
        key=f"editorial-images/99999999-9999-9999-9999-999999999999/{digest}",
        size=len(b"correct"),
        sha256=digest,
    )
    manifest = _MANIFEST.model_copy(update={"attachments": [attachment]})
    settings = ImageStorageSettings.model_validate(
        {
            "endpoint": "https://target.storage.example.test",
            "region": "eu-central-1",
            "bucket": "restored-images",
            "access_key": "test-access",
            "secret_key": "test-secret",
        }
    )
    monkeypatch.setattr(restore, "storage_settings", lambda _prefix: settings)
    monkeypatch.setattr(restore, "storage_client", lambda _settings: storage)
    with Stubber(storage) as stub:
        stub.add_response(
            "get_object",
            {"Body": StreamingBody(BytesIO(b"changed"), 7), "ContentLength": 7},
            {"Bucket": "restored-images", "Key": attachment.key},
        )
        with pytest.raises(BackupError, match="Контрольная сумма вложения"):
            restore.verify_attachments(manifest)
        stub.assert_no_pending_responses()


@pytest.mark.postgres
async def test_snapshot_includes_unattached_and_shared_cover_once(
    migrated_schema: Settings,
) -> None:
    import psycopg

    url = migrated_schema.sqlalchemy_url().set(drivername="postgresql")
    with psycopg.connect(url.render_as_string(hide_password=False)) as conn:
        schema = conn.execute("SELECT current_schema()").fetchone()
        assert schema and backup._image_files(conn, schema[0]) == []
        conn.execute(
            "CREATE TEMP TABLE editorial_development_cover AS "
            "SELECT 1 AS version, %s::text AS sha256, 200 AS size",
            ("1" * 64,),
        )
        conn.execute(
            "CREATE TEMP TABLE editorial_draft_images "
            "(draft_id uuid, shared_cover boolean, sha256 text, size integer)"
        )
        scope = conn.execute(
            "SELECT nspname FROM pg_namespace WHERE oid=pg_my_temp_schema()"
        ).fetchone()
        assert scope
        assert backup._image_files(conn, scope[0]) == [("development", "1" * 64, 200)]
        conn.execute(
            "INSERT INTO editorial_draft_images "
            "SELECT gen_random_uuid(),true,sha256,size FROM editorial_development_cover "
            "CROSS JOIN generate_series(1,3)"
        )
        conn.execute(
            "INSERT INTO editorial_draft_images VALUES (gen_random_uuid(),true,%s,100)", ("2" * 64,)
        )
        assert backup._image_files(conn, scope[0]) == [
            ("development", "1" * 64, 200),
            ("development", "2" * 64, 100),
        ]
        Attachment(key=f"editorial-images/development/{'1' * 64}", size=200, sha256="1" * 64)
