import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
from PIL import Image
from pydantic import JsonValue, SecretStr

from aelev_media_engine.adapters.linkedin import publisher
from aelev_media_engine.adapters.linkedin.account import LinkedInAccount
from aelev_media_engine.adapters.linkedin.formatting import (
    TEXT_LIMIT,
    encode_commentary,
    preview_format,
    validate_control,
)
from aelev_media_engine.adapters.linkedin.publisher import LinkedInPublisher
from aelev_media_engine.editorial.image_api import image_view
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.models import DraftImage, Language
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError, ExternalResponse

_ORGANIZATION_URL = "https://www.linkedin.com/company/editorial"
_ORGANIZATION_ID = "5515715"
_AUTHOR = f"urn:li:organization:{_ORGANIZATION_ID}"
_POST_ID = "urn:li:ugcPost:68447855235931240"
_POST_PATH = "/rest/posts/" + quote(_POST_ID, safe="")
_IMAGE_ID = "urn:li:image:C4E10AQFoyyAjHPMQuQ"
_IMAGE_PATH = "/rest/images/" + quote(_IMAGE_ID, safe="")
_UPLOAD_URL = "https://www.linkedin.com/dms-uploads/C4E10AQFoyyAjHPMQuQ/uploaded-image/0?ut=fixture"
_CREATED = datetime(2026, 12, 11, 12, tzinfo=UTC)
_TOKEN = SecretStr("fixture-linkedin-access-token")

type LinkedInFixture = tuple[LinkedInPublisher, LinkedInAccount, AsyncMock, AsyncMock, AsyncMock]


@pytest.fixture
def adapter_fixture() -> LinkedInFixture:
    account = LinkedInAccount(uuid4(), _ORGANIZATION_URL, _ORGANIZATION_ID)
    vault = AsyncMock(spec=CredentialVault)
    vault.resolve.return_value = _TOKEN
    session = AsyncMock()
    storage = AsyncMock(spec=ImageStorage)
    adapter = LinkedInPublisher(account, vault, _sessions(session), storage)
    return adapter, account, vault, session, storage


def _sessions(session: AsyncMock) -> MagicMock:
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    factory.begin.return_value.__aenter__.return_value = session
    return factory


def _control(account: LinkedInAccount) -> ControlDeliveryRequest:
    return ControlDeliveryRequest(
        attempt_id=uuid4(),
        route_id=uuid4(),
        destination_url=account.organization_url,
        language=Language("ru"),
        credential_ref=str(account.credential_id),
        title="Заголовок",
        text="Сборка (тест).",
    )


def _automatic(account: LinkedInAccount) -> AutomaticDeliveryRequest:
    control = _control(account)
    return AutomaticDeliveryRequest(
        attempt_id=control.attempt_id,
        route_id=control.route_id,
        destination_id=uuid4(),
        destination_url=control.destination_url,
        language=control.language,
        credential_ref=control.credential_ref,
        title=control.title,
        text=control.text,
        source_attribution="link",
        source_url="https://example.org/article#chapter",
        tags=("#Engineering", "#Research"),
    )


def _photo() -> tuple[DraftImage, bytes]:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "blue").save(buffer, format="PNG")
    content = buffer.getvalue()
    record = DraftImage(
        id=uuid4(),
        draft_id=uuid4(),
        author_id=uuid4(),
        media_type="image/png",
        size=len(content),
        sha256=sha256(content).hexdigest(),
        active=True,
        draft_version=2,
        created_at=_CREATED,
    )
    return record, content


def _bind_photo(
    request: AutomaticDeliveryRequest,
    session: AsyncMock,
    storage: AsyncMock,
    *,
    prepared: str | None = None,
) -> tuple[AutomaticDeliveryRequest, AutomaticDeliveryAttempt, DraftImage, bytes]:
    record, content = _photo()
    image = image_view(record)
    request = replace(request, image=image)
    attempt = AutomaticDeliveryAttempt(
        id=request.attempt_id,
        adapter_key="linkedin",
        destination_id=request.destination_id,
        destination_url=request.destination_url,
        state="reserved",
        send_number=1,
        request_snapshot={
            "credential_ref": request.credential_ref,
            "image": image.model_dump(mode="json"),
        },
        prepared_media_reference=prepared,
    )

    def get(model: type[object], identifier: UUID, *, with_for_update: bool = False) -> object:
        if model is DraftImage:
            assert identifier == record.id and not with_for_update
            return record
        assert model is AutomaticDeliveryAttempt and identifier == attempt.id
        return attempt

    session.get.side_effect = get
    storage.get.return_value = content
    return request, attempt, record, content


def _response(
    status: int,
    body: dict[str, JsonValue] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> ExternalResponse:
    return ExternalResponse(
        status,
        "application/json" if body is not None else None,
        headers or {},
        b"" if body is None else json.dumps(body).encode(),
        "https://api.linkedin.com",
    )


def _initialize_upload(url: str = _UPLOAD_URL) -> ExternalResponse:
    return _response(
        200,
        {
            "value": {
                "image": _IMAGE_ID,
                "uploadUrl": url,
                "uploadUrlExpiresAt": int(utc_now().timestamp() * 1000) + 60_000,
            },
        },
    )


def _post(
    commentary: str, image: str | None = None, at: datetime = _CREATED
) -> dict[str, JsonValue]:
    return {
        "id": _POST_ID,
        "author": _AUTHOR,
        "commentary": commentary,
        "lifecycleState": "PUBLISHED",
        "visibility": "PUBLIC",
        "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": []},
        "publishedAt": int(at.timestamp() * 1000),
        "content": {"media": {"id": image}} if image else {},
    }


@pytest.mark.parametrize("with_photo", [False, True])
async def test_release_and_confirm_exact_post(
    adapter_fixture: LinkedInFixture,
    monkeypatch: pytest.MonkeyPatch,
    with_photo: bool,
) -> None:
    adapter, account, vault, session, storage = adapter_fixture
    request = _automatic(account)
    rendered = (
        "Заголовок\n\nСборка (тест).\n\nhttps://example.org/article#chapter\n\n"
        "#Engineering #Research"
    )
    wire = encode_commentary(rendered)
    assert wire == (
        "Заголовок\n\nСборка \\(тест\\).\n\nhttps://example.org/article\\#chapter"
        "\n\n#Engineering #Research"
    )
    stored = wire.replace("#Engineering", r"{hashtag|\#|Engineering}")
    replies = []
    upload = AsyncMock(return_value=_response(201))
    monkeypatch.setattr(publisher, "linkedin_upload", upload)
    if with_photo:
        request, attempt, record, content = _bind_photo(request, session, storage)
        replies.append(_initialize_upload())
        replies.append(_response(200, {"id": _IMAGE_ID, "owner": _AUTHOR, "status": "AVAILABLE"}))
    replies.extend(
        [
            _response(201, headers={"x-restli-id": _POST_ID}),
            _response(200, _post(stored, image=_IMAGE_ID if with_photo else None)),
        ]
    )
    call = AsyncMock(side_effect=replies)
    monkeypatch.setattr(publisher, "linkedin_request", call)

    assert adapter.supports_content(request)
    assert preview_format(request).text == rendered
    sent = await adapter.publish(request)
    assert sent.state == "accepted"
    if with_photo:
        assert attempt.prepared_media_reference == _IMAGE_ID
        storage.get.assert_awaited_once_with(record.object_key, record.size)
        upload.assert_awaited_once_with(_UPLOAD_URL, _TOKEN, content, "image/png")
        assert call.await_args_list[0].args == (
            "POST",
            "/rest/images?action=initializeUpload",
            _TOKEN,
        )
        assert call.await_args_list[1].args == ("GET", _IMAGE_PATH, _TOKEN)
    else:
        upload.assert_not_awaited()
    creation = call.await_args_list[-1]
    assert creation.args == ("POST", "/rest/posts", _TOKEN)
    assert creation.kwargs["data"]["author"] == _AUTHOR
    assert creation.kwargs["data"]["commentary"] == wire
    if with_photo:
        assert creation.kwargs["data"]["content"] == {"media": {"id": _IMAGE_ID}}
    else:
        assert "content" not in creation.kwargs["data"]
    confirmed = await adapter.lookup(request, sent.provider_reference)
    assert (confirmed.state, confirmed.provider_post_id, confirmed.published_at) == (
        "published",
        _POST_ID,
        _CREATED,
    )
    assert call.await_args_list[-1].args == ("GET", _POST_PATH, _TOKEN)
    assert vault.resolve.await_args.args[1:] == (account.credential_id, account.scope)


@pytest.mark.parametrize(
    ("status", "state", "reason"),
    [
        (201, "unknown", None),
        (400, "absent", "invalid_post"),
        (401, "absent", "authentication"),
        (403, "absent", "permission"),
        (409, "unknown", None),
        (422, "absent", "invalid_post"),
        (429, "absent", "rate_limited"),
        (503, "unknown", None),
    ],
)
async def test_classify_submit_response_without_resending(
    adapter_fixture: LinkedInFixture,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    state: str,
    reason: str | None,
) -> None:
    adapter, account, *_ = adapter_fixture
    monkeypatch.setattr(publisher, "utc_now", lambda: _CREATED)
    request = _control(account)
    call = AsyncMock(
        return_value=_response(status, headers={"retry-after": "120"} if status == 429 else {})
    )
    monkeypatch.setattr(publisher, "linkedin_request", call)
    result = await adapter.publish(request)
    assert (result.state, result.rejection, result.provider_reference) == (state, reason, None)
    if status == 429:
        assert result.retry_at == _CREATED + timedelta(seconds=120)
    assert (await adapter.lookup(request, None)).state == "unknown"
    call.assert_awaited_once()


async def test_ambiguous_network_call_and_wrong_target(
    adapter_fixture: LinkedInFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, account, vault, *_ = adapter_fixture
    request = _control(account)
    call = AsyncMock(side_effect=ExternalRequestError("timeout"))
    monkeypatch.setattr(publisher, "linkedin_request", call)
    assert (await adapter.publish(replace(request, credential_ref=str(uuid4())))).state == "unknown"
    call.assert_not_awaited()
    assert (await adapter.publish(request)).state == "unknown"
    assert (await adapter.lookup(request, None)).state == "unknown"
    assert (await adapter.lookup(request, f"linkedin:v1:{uuid4()}:{_POST_ID}|-")).state == "unknown"
    vault.resolve.side_effect = CredentialUnavailable()
    assert (await adapter.publish(request)).rejection == "credential_unavailable"
    call.assert_awaited_once()


@pytest.mark.parametrize("condition", ["wrong-upload", "owner", "timeout", "integrity"])
async def test_pre_submit_photo_failure_can_retry_without_posting(
    adapter_fixture: LinkedInFixture,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
) -> None:
    adapter, account, _, session, storage = adapter_fixture
    request, attempt, _, _ = _bind_photo(_automatic(account), session, storage)
    if condition == "integrity":
        storage.get.return_value = b"wrong content"
    url = _UPLOAD_URL.replace("C4E10", "A2F10") if condition == "wrong-upload" else _UPLOAD_URL
    initial = _initialize_upload(url)
    readback = _response(
        200,
        {
            "id": _IMAGE_ID,
            "owner": "urn:li:organization:42" if condition == "owner" else _AUTHOR,
            "status": "PROCESSING" if condition == "timeout" else "AVAILABLE",
        },
    )
    call = AsyncMock(side_effect=[initial, readback])
    upload = AsyncMock(return_value=_response(201))
    monkeypatch.setattr(publisher, "linkedin_request", call)
    monkeypatch.setattr(publisher, "linkedin_upload", upload)
    if condition == "timeout":
        monkeypatch.setattr(publisher, "_MEDIA_PREPARATION_TIMEOUT", 0.01)
    result = await adapter.publish(request)
    assert (result.state, result.rejection) == ("absent", "temporary_failure")
    assert all(item.args[1] != "/rest/posts" for item in call.await_args_list)
    if condition in ("wrong-upload", "integrity"):
        upload.assert_not_awaited()
        assert attempt.prepared_media_reference is None
    else:
        assert attempt.prepared_media_reference == _IMAGE_ID


@pytest.mark.parametrize("rate_limited", [False, True])
async def test_next_worker_reuses_photo_after_waiting_for_linkedin(
    adapter_fixture: LinkedInFixture,
    monkeypatch: pytest.MonkeyPatch,
    rate_limited: bool,
) -> None:
    adapter, account, vault, session, storage = adapter_fixture
    request, attempt, _, content = _bind_photo(_automatic(account), session, storage)
    first_status = (
        _response(429, headers={"retry-after": "5"})
        if rate_limited
        else _response(200, {"id": _IMAGE_ID, "owner": _AUTHOR, "status": "PROCESSING"})
    )
    api = AsyncMock(
        side_effect=[
            _initialize_upload(),
            first_status,
            _response(200, {"id": _IMAGE_ID, "owner": _AUTHOR, "status": "AVAILABLE"}),
            _response(201, headers={"x-restli-id": _POST_ID}),
        ]
    )
    upload = AsyncMock(return_value=_response(201))
    monkeypatch.setattr(publisher, "linkedin_request", api)
    monkeypatch.setattr(publisher, "linkedin_upload", upload)
    if not rate_limited:
        monkeypatch.setattr(publisher, "_MEDIA_PREPARATION_TIMEOUT", 0.01)
    waiting = await adapter.publish(request)
    assert waiting.state == "absent"
    assert waiting.rejection == ("rate_limited" if rate_limited else "temporary_failure")
    assert attempt.prepared_media_reference == _IMAGE_ID

    # Очередь сохраняет материал и увеличивает номер при следующей отправке.
    attempt.send_number += 1
    new_worker = LinkedInPublisher(account, vault, _sessions(session), storage)
    monkeypatch.setattr(publisher, "_MEDIA_PREPARATION_TIMEOUT", 10)
    accepted = await new_worker.publish(request)
    assert accepted.state == "accepted"
    upload.assert_awaited_once_with(_UPLOAD_URL, _TOKEN, content, "image/png")
    assert [entry.args[1] for entry in api.await_args_list] == [
        "/rest/images?action=initializeUpload",
        _IMAGE_PATH,
        _IMAGE_PATH,
        "/rest/posts",
    ]
    assert storage.get.await_count == 1


@pytest.mark.parametrize(
    ("was_prepared", "http_status", "media_status", "cleared"),
    [
        (True, 200, "PROCESSING_FAILED", True),
        (True, 404, None, True),
        (False, 404, None, False),
        (True, 503, None, False),
    ],
)
async def test_clear_only_a_definitively_unusable_uploaded_image(
    adapter_fixture: LinkedInFixture,
    monkeypatch: pytest.MonkeyPatch,
    was_prepared: bool,
    http_status: int,
    media_status: str | None,
    cleared: bool,
) -> None:
    adapter, account, _, session, storage = adapter_fixture
    request, attempt, _, _ = _bind_photo(
        _automatic(account), session, storage, prepared=_IMAGE_ID if was_prepared else None
    )
    if was_prepared:
        attempt.send_number += 1
    body: dict[str, JsonValue] | None = (
        {"id": _IMAGE_ID, "owner": _AUTHOR, "status": media_status} if media_status else None
    )
    result = _response(http_status, body)
    replies = [result] if was_prepared else [_initialize_upload(), result]
    api = AsyncMock(side_effect=replies)
    monkeypatch.setattr(publisher, "linkedin_request", api)
    monkeypatch.setattr(publisher, "linkedin_upload", AsyncMock(return_value=_response(201)))
    repeated = await adapter.publish(request)
    assert (repeated.state, repeated.rejection) == ("absent", "temporary_failure")
    assert attempt.prepared_media_reference == (None if cleared else _IMAGE_ID)
    assert api.await_count == len(replies)
    assert api.await_args_list[-1].args == ("GET", _IMAGE_PATH, _TOKEN)


async def test_prepared_media_cannot_be_published_by_a_replaced_send(
    adapter_fixture: LinkedInFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, account, _, session, storage = adapter_fixture
    request, attempt, _, _ = _bind_photo(_automatic(account), session, storage, prepared=_IMAGE_ID)

    async def read_status(*_args: object) -> ExternalResponse:
        attempt.send_number += 1
        return _response(200, {"id": _IMAGE_ID, "owner": _AUTHOR, "status": "AVAILABLE"})

    api = AsyncMock(side_effect=read_status)
    monkeypatch.setattr(publisher, "linkedin_request", api)
    assert (await adapter.publish(request)).rejection == "temporary_failure"
    assert attempt.prepared_media_reference == _IMAGE_ID
    api.assert_awaited_once_with("GET", _IMAGE_PATH, _TOKEN)


@pytest.mark.parametrize(
    "changes",
    [
        {"author": "urn:li:organization:7842"},
        {"commentary": "Другой пост"},
        {"lifecycleState": "DRAFT"},
        {"visibility": "CONNECTIONS"},
        {"distribution": {"feedDistribution": "NONE"}},
        {"distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [{"markets": []}]}},
        {"content": {"media": {"id": _IMAGE_ID}}},
    ],
)
async def test_unverified_post_retains_receipt(
    adapter_fixture: LinkedInFixture,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, JsonValue],
) -> None:
    adapter, account, *_ = adapter_fixture
    request = _control(account)
    read = _post(encode_commentary("Заголовок\n\nСборка (тест)."))
    call = AsyncMock(return_value=_response(200, read | changes))
    monkeypatch.setattr(publisher, "linkedin_request", call)
    receipt = f"linkedin:v1:{request.attempt_id}:{_POST_ID}|-"
    checked = await adapter.lookup(request, receipt)
    assert checked.state == "unknown"
    assert checked.provider_reference == receipt
    call.assert_awaited_once()


async def test_manual_post_url_uses_provider_and_exact_time(
    adapter_fixture: LinkedInFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, account, *_ = adapter_fixture
    request = _automatic(account)
    wire = encode_commentary(preview_format(request).text)
    service = AsyncMock(return_value=_response(200, _post(wire)))
    monkeypatch.setattr(publisher, "linkedin_request", service)
    link = f"https://www.linkedin.com/feed/update/{_POST_ID}/"
    assert (
        await adapter.verify_publication_url(
            request, link.replace("www.linkedin.com", "untrusted.example"), reserved_at=_CREATED
        )
    ).state == "unknown"
    service.assert_not_awaited()
    assert (
        await adapter.verify_publication_url(
            request, link, reserved_at=_CREATED - timedelta(minutes=1, seconds=1)
        )
    ).state == "unknown"
    verified = await adapter.verify_publication_url(request, link, reserved_at=_CREATED)
    assert (verified.state, verified.provider_post_id) == ("published", _POST_ID)
    for item in service.await_args_list:
        assert item.args == ("GET", _POST_PATH, _TOKEN)


async def test_photo_verification_requires_the_uploaded_image(
    adapter_fixture: LinkedInFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, account, *_ = adapter_fixture
    record, _ = _photo()
    request = replace(_automatic(account), image=image_view(record))
    wire = encode_commentary(preview_format(request).text)
    receipt = f"linkedin:v1:{request.attempt_id}:{_POST_ID}|{_IMAGE_ID}"
    service = AsyncMock(return_value=_response(200, _post(wire, "urn:li:image:AnotherImage")))
    monkeypatch.setattr(publisher, "linkedin_request", service)
    result = await adapter.lookup(request, receipt)
    assert result.state == "unknown"
    assert result.provider_reference == receipt
    service.assert_awaited_once_with("GET", _POST_PATH, _TOKEN)


def test_commentary_preview_and_utf16_limit() -> None:
    assert TEXT_LIMIT.maximum == 3_000
    assert validate_control(None, "🚀" * 1_500) == "🚀" * 1_500
    assert encode_commentary("@[Partner](urn:li:organization:1) #Research") == (
        r"\@\[Partner\]\(urn:li:organization:1\) #Research"
    )
    with pytest.raises(ValueError, match="3001"):
        validate_control(None, "🚀" * 1_500 + "!")
    with pytest.raises(ValueError, match="3002"):
        validate_control(None, "[" * 1_501)
