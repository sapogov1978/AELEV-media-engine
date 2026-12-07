import asyncio
from collections.abc import AsyncIterator
from hashlib import sha256
from io import BytesIO

import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber
from conftest import run_cli
from httpx import ASGITransport, AsyncClient, Response
from PIL import Image
from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import _editorial_token
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.image_storage import (
    ImageStorageSettings,
    ImageStorageUnavailable,
    S3ImageStorage,
)
from aelev_media_engine.editorial.images import MAX_IMAGE_BYTES
from aelev_media_engine.editorial.models import DraftImage

_CONTENT = "/api/v1/content"


def _png(color: str, *, size: tuple[int, int] = (2, 2)) -> bytes:
    with BytesIO() as target, Image.new("RGB", size, color) as image:
        image.save(target, format="PNG")
        return target.getvalue()


class ImageStorageFixture:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts = 0
        self.fail_after_write = False

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        assert media_type == "image/png"
        assert self.objects.get(key, content) == content
        self.puts += 1
        self.objects[key] = content
        if self.fail_after_write:
            raise ImageStorageUnavailable("Ответ о сохранении не получен")

    async def get(self, key: str, size: int) -> bytes:
        return self.objects[key]


@pytest.fixture
def image_storage() -> ImageStorageFixture:
    return ImageStorageFixture()


@pytest.fixture
async def editor(
    migrated_schema: Settings, image_storage: ImageStorageFixture
) -> AsyncIterator[AsyncClient]:
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        image_storage=image_storage,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        yield client


async def _own(client: AsyncClient, headers: dict[str, str]) -> str:
    response = await client.post(
        _CONTENT,
        headers=headers,
        json={"language": "ru", "title": "Рынок", "text": "Разбираем рынок."},
    )
    assert response.status_code == 201, response.text
    assert response.json()["image"] is None
    return f"{_CONTENT}/{response.json()['id']}"


async def _upload(
    client: AsyncClient,
    url: str,
    headers: dict[str, str],
    content: bytes,
    version: int,
    *,
    media_type: str = "image/png",
) -> Response:
    return await client.put(
        url + "/image",
        params={"version": version},
        headers=headers,
        files={"image": ("chart.png", content, media_type)},
    )


@pytest.mark.postgres
async def test_upload_replace_and_detach_preserve_previous_image(
    editor: AsyncClient,
    migrated_schema: Settings,
    image_storage: ImageStorageFixture,
    database_sessions: async_sessionmaker[AsyncSession],
) -> None:
    author = await _editorial_token(editor, "post-writer", "editor")
    other = await _editorial_token(editor, "other-writer")
    url = await _own(editor, author)
    first = _png("blue")
    assert (await _upload(editor, url, {}, first, 1)).status_code == 403
    assert (await _upload(editor, url, other, first, 1)).status_code == 403
    assert (
        await _upload(editor, url, author, first, 1, media_type="image/jpeg")
    ).status_code == 422
    assert (await _upload(editor, url, author, b"broken", 1)).status_code == 422
    assert (
        await _upload(editor, url, author, first + bytes(MAX_IMAGE_BYTES), 1)
    ).status_code == 413
    assert (
        await _upload(editor, url, author, _png("red", size=(3000, 3000)), 1)
    ).status_code == 422

    upload = await _upload(editor, url, author, first, 1)
    assert upload.status_code == 200, upload.text
    added = upload.json()
    assert added["version"] == 2
    assert added["image"]["sha256"] == sha256(first).hexdigest()
    assert (await _upload(editor, url, author, first, 1)).json() == added
    assert image_storage.puts == 1
    draft = (await editor.get(url, headers=author)).json()
    assert draft["image"] == added["image"] and draft["version"] == 2
    image_url = draft["image"]["url"]
    download = await editor.get(image_url, headers=author)
    assert download.status_code == 200 and download.content == first
    assert download.headers["Content-Type"] == "image/png"
    assert download.headers["Cache-Control"] == "private, no-store"
    assert (await editor.get(image_url, headers=other)).content == first

    competing = await asyncio.gather(
        _upload(editor, url, author, _png("red"), 2),
        _upload(editor, url, author, _png("black"), 2),
    )
    assert {item.status_code for item in competing} == {200, 409}
    new = next(item.json() for item in competing if item.status_code == 200)
    assert new["version"] == 3
    assert new["image"]["id"] != draft["image"]["id"]
    assert (await editor.get(image_url, headers=author)).status_code == 404
    assert (await editor.delete(url + "/image?version=2", headers=author)).status_code == 409
    assert (await editor.delete(url + "/image?version=3", headers=author)).status_code == 204
    assert (await editor.get(url + "/image", headers=author)).status_code == 404
    draft = (await editor.get(url, headers=author)).json()
    assert draft["version"] == 4 and draft["image"] is None
    async with database_sessions() as session:
        history = (await session.scalars(select(DraftImage))).all()
        assert len(history) == len(image_storage.objects) == 2
        assert all(
            not image.active and image.object_key in image_storage.objects for image in history
        )

    with pytest.raises(AssertionError, match="Нельзя убрать сохранённые вложения"):
        run_cli(migrated_schema, "alembic", "downgrade", "0017_publication_targets")
    assert (await editor.get(url, headers=author)).json()["version"] == 4


@pytest.mark.postgres
async def test_unknown_storage_result_can_be_retried(
    editor: AsyncClient, image_storage: ImageStorageFixture
) -> None:
    url = await _own(editor, csrf(editor))
    first = _png("blue")
    image_storage.fail_after_write = True
    assert (await _upload(editor, url, csrf(editor), first, 1)).status_code == 503
    assert (await editor.get(url)).json()["version"] == 1
    image_storage.fail_after_write = False
    success = await _upload(editor, url, csrf(editor), first, 1)
    assert success.status_code == 200 and success.json()["version"] == 2
    assert image_storage.puts == 2 and len(image_storage.objects) == 1

    key = next(iter(image_storage.objects))
    image_storage.objects[key] = bytes(len(first))
    broken = await editor.get(success.json()["image"]["url"])
    assert broken.status_code == 503
    assert "Контрольная сумма" in broken.json()["detail"]


def test_swagger_can_open_file_picker_without_storage() -> None:
    settings = Settings(database_url=SecretStr("postgresql://test@localhost/media"))
    app = create_app(settings)
    operation = app.openapi()["paths"]["/api/v1/content/{draft_id}/image"]["put"]
    request_type = operation["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert request_type["required"] == ["image"]
    assert request_type["properties"]["image"]["format"] == "binary"
    assert operation["security"] == [{"Bearer": []}]


@pytest.mark.asyncio
async def test_private_s3_adapter_uses_path_style_verified_bytes() -> None:
    storage = S3ImageStorage(
        ImageStorageSettings(
            endpoint="https://storage.example.test",
            region="eu-central-1",
            bucket="editorial-images",
            access_key=SecretStr("fixture-id"),
            secret_key=SecretStr("fixture-secret"),
        )
    )
    client = storage._client
    assert getattr(client.meta.config, "s3", None) == {"addressing_style": "path"}
    assert getattr(client.meta.config, "signature_version", None) == "s3v4"
    payload = _png("green")
    parameters = {"Bucket": "editorial-images", "Key": "editorial-images/draft/hash"}
    try:
        with Stubber(client) as stub:
            stub.add_response(
                "put_object",
                {},
                {
                    **parameters,
                    "Body": payload,
                    "ContentType": "image/png",
                    "CacheControl": "private, no-store",
                },
            )
            stub.add_response(
                "get_object",
                {
                    "Body": StreamingBody(BytesIO(payload), len(payload)),
                    "ContentLength": len(payload),
                },
                parameters,
            )
            stub.add_client_error("get_object", service_error_code="NoSuchKey")
            await storage.put(parameters["Key"], payload, "image/png")
            assert await storage.get(parameters["Key"], len(payload)) == payload
            with pytest.raises(ImageStorageUnavailable):
                await storage.get(parameters["Key"], len(payload))
            stub.assert_no_pending_responses()
    finally:
        storage.close()


def test_storage_configuration_requires_all_fields_and_https() -> None:
    assert ImageStorageSettings.from_environment({}) is None
    with pytest.raises(ValidationError):
        ImageStorageSettings.from_environment({"AELEV_MEDIA_IMAGE_S3_BUCKET": "private-bucket"})
    with pytest.raises(ValidationError):
        ImageStorageSettings(
            endpoint="http://storage.example.test",
            region="eu-central-1",
            bucket="private-bucket",
            access_key=SecretStr("fixture-id"),
            secret_key=SecretStr("fixture-secret"),
        )
