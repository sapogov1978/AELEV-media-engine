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


def _jpeg(color: str = "blue") -> bytes:
    with BytesIO() as target, Image.new("RGB", (64, 36), color) as image:
        image.save(target, format="JPEG")
        return target.getvalue()


class ImageStorageFixture:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts = 0
        self.fail_after_write = False

    async def put(self, key: str, content: bytes, media_type: str) -> None:
        assert media_type in {"image/png", "image/jpeg"}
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


@pytest.mark.postgres
async def test_development_cover_binds_new_and_existing_drafts_and_keeps_approval(
    editor: AsyncClient,
    image_storage: ImageStorageFixture,
    database_sessions: async_sessionmaker[AsyncSession],
    migrated_schema: Settings,
) -> None:
    from uuid import UUID, uuid4

    from test_development_release import prepare_channel_selection_draft
    from test_publication_targets import _approve_texts, _confirm

    from aelev_media_engine.jobs import utc_now
    from aelev_media_engine.publication.models import PublicationApproval

    cover = "/api/v1/settings/development-cover"
    assert (await editor.get(cover)).json() == {"version": 0, "size": None}
    draft_id = await prepare_channel_selection_draft(editor, database_sessions)
    path = f"{_CONTENT}/{draft_id}"
    release = f"/api/v1/approvals/{draft_id}"
    review = await _approve_texts(editor, database_sessions, draft_id, photo=False)
    preview = (await editor.get(release)).json()
    assert preview["blocker"] == "cover_required"
    rejected = await editor.post(
        release, headers=csrf(editor), json={"expected_preview_token": preview["preview_token"]}
    )
    assert rejected.status_code == 409 and "обложку" in rejected.text

    # В предыдущей версии редактор мог согласовать выпуск без фото.
    legacy = uuid4()
    async with database_sessions.begin() as session:
        session.add(
            PublicationApproval(
                id=legacy,
                draft_id=UUID(draft_id),
                draft_version=preview["draft_version"],
                selection_version=preview["selection_version"],
                editor_id=UUID(review["decision"]["editor_id"]),
                review_id=UUID(review["decision"]["id"]),
                preview_token=preview["preview_token"],
                targets=preview["targets"],
                created_at=utc_now(),
            )
        )
    assert not (await editor.get(release)).json()["approval"]["current"]

    async def save(version: int, data: bytes, media_type: str = "image/jpeg") -> Response:
        return await editor.put(
            cover,
            params={"version": version},
            headers=csrf(editor),
            files={"image": ("cover.jpg", data, media_type)},
        )

    assert (await save(0, _png("blue"), "image/png")).status_code == 422
    assert (await save(0, _jpeg() + bytes(1_000_000))).status_code == 422
    first = _jpeg()
    response = await save(0, first)
    assert response.status_code == 200, response.text
    assert (await save(0, first)).json() == response.json()
    assert image_storage.puts == 1
    assert (await editor.get(cover + "/image?version=1")).content == first
    assert (await save(0, _jpeg("red"))).status_code == 409
    original = (await editor.get(path)).json()
    assert (await editor.get(original["image"]["url"])).content == first
    assert (
        await editor.delete(
            path + "/image", params={"version": original["version"]}, headers=csrf(editor)
        )
    ).status_code == 409
    from test_publication_targets import _accept_localized

    await _accept_localized(editor, path)
    current = (await editor.get(release)).json()
    approval = await _confirm(editor, draft_id, current["preview_token"])
    assert approval["image_id"] == original["image"]["id"]
    assert UUID(approval["id"]) != legacy
    async with database_sessions() as session:
        assert (await session.get_one(PublicationApproval, legacy)).image_id is None
    second = await editor.post(
        f"{_CONTENT}/from-source",
        headers=csrf(editor),
        json={
            "source_revision_id": original["source_revision_id"],
            "language": "ru",
            "text": "Вторая версия.",
            "reader_impact": "Результат проверки.",
        },
    )
    assert second.status_code == 201, second.text
    assert second.json()["image"]["sha256"] == original["image"]["sha256"]
    assert image_storage.puts == 1
    replacement = _jpeg("red")
    assert (await save(1, replacement)).status_code == 200
    assert (await editor.get(cover + "/image?version=1")).status_code == 404
    assert (await editor.get(original["image"]["url"])).content == first
    assert (await editor.get(release)).json()["approval"]["current"]
    updated = (await editor.get(f"{_CONTENT}/{second.json()['id']}")).json()
    assert (await editor.get(updated["image"]["url"])).content == replacement
    with pytest.raises(AssertionError, match="Откат удалит ссылки"):
        run_cli(migrated_schema, "alembic", "downgrade", "0077_delete_platforms")


@pytest.mark.postgres
async def test_cannot_release_own_text_without_photo(editor: AsyncClient) -> None:
    from test_editorial_translation import _approve_original

    created = await editor.post(
        _CONTENT,
        headers=csrf(editor),
        json={"language": "ru", "text": "Проверяем выпуск.", "author_approved": True},
    )
    path = f"{_CONTENT}/{created.json()['id']}"
    await _approve_original(editor, path)
    endpoint = f"/api/v1/approvals/{created.json()['id']}"
    preview = (await editor.get(endpoint)).json()
    assert preview["blocker"] == "image_required" and not preview["own_release_ready"]
    for now in (True, False):
        result = await editor.post(
            endpoint,
            headers=csrf(editor),
            json={"expected_preview_token": preview["preview_token"], "publish_now": now},
        )
        assert result.status_code == 409 and "фото" in result.text


@pytest.mark.postgres
async def test_external_web_photo_and_manual_fallback(
    editor: AsyncClient, image_storage: ImageStorageFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aelev_media_engine.editorial import material_probe
    from aelev_media_engine.jobs import utc_now
    from aelev_media_engine.security.egress import ExternalResponse
    from aelev_media_engine.source_adapters.pages import source_photo

    async def article(url: str) -> str:
        image = "/images/article.jpg" if url.endswith("/story") else "https://other.test/stock.jpg"
        return f'<head><meta property="og:image" content="{image}"></head>'

    async def load(_scope: object, url: str, **kwargs: object) -> ExternalResponse:
        assert url == "https://news.test/images/article.jpg"
        assert kwargs["allowed_origins"] == ("https://news.test",)
        assert kwargs["max_redirects"] == 0
        return ExternalResponse(200, "image/jpeg", {}, _jpeg(), url)

    monkeypatch.setattr(material_probe, "fetch_linked_article_page", article)
    monkeypatch.setattr(source_photo, "request_external", load)
    for name in ("story", "another"):
        draft = await editor.post(
            _CONTENT + "/external",
            headers=csrf(editor),
            json={
                "language": "ru",
                "material_language": "en",
                "text": "Новость редакции.",
                "url": f"https://news.test/{name}",
                "published_at": utc_now().isoformat(),
            },
        )
        assert draft.status_code == 201, draft.text
        card = draft.json()
        assert image_storage.puts == 1
        if name == "story":
            assert (await editor.get(card["image"]["url"])).content == _jpeg()
        else:
            assert card["image"] is None
            result = await _upload(
                editor, f"{_CONTENT}/{card['id']}", csrf(editor), _png("red"), card["version"]
            )
            assert result.status_code == 200, result.text
            assert (await editor.get(result.json()["image"]["url"])).content == _png("red")
