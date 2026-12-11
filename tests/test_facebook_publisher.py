from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import SecretStr

from aelev_media_engine.adapters.facebook import publisher
from aelev_media_engine.adapters.facebook.account import FacebookAccount
from aelev_media_engine.adapters.facebook.formatting import TEXT_LIMIT, preview_format
from aelev_media_engine.adapters.facebook.publisher import FacebookPublisher
from aelev_media_engine.adapters.facebook.transport import FacebookGraphError
from aelev_media_engine.editorial.image_api import image_view
from aelev_media_engine.editorial.image_storage import ImageStorage
from aelev_media_engine.editorial.models import DraftImage, Language
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError

_PAGE_ID = "1042"
_PAGE_URL = "https://www.facebook.com/1042"
_POST_ID = "1042_2021"
_POST_URL = "https://www.facebook.com/1042/posts/pfbidSomePost"
_PHOTO_ID = "3022"
_CREATED = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
_TOKEN = SecretStr("fixture-page-access-token")


@pytest.fixture
def facebook() -> tuple[FacebookPublisher, FacebookAccount, AsyncMock, AsyncMock, AsyncMock]:
    account = FacebookAccount(uuid4(), _PAGE_URL, _PAGE_ID)
    vault = AsyncMock(spec=CredentialVault)
    vault.resolve.return_value = _TOKEN
    sessions = MagicMock()
    session = AsyncMock()
    sessions.return_value.__aenter__.return_value = session
    image_storage = AsyncMock(spec=ImageStorage)
    return (
        FacebookPublisher(account, vault, sessions, image_storage),
        account,
        vault,
        session,
        image_storage,
    )


def _control(account: FacebookAccount) -> ControlDeliveryRequest:
    return ControlDeliveryRequest(
        attempt_id=uuid4(),
        route_id=uuid4(),
        destination_url=account.page_url,
        language=Language("ru"),
        credential_ref=str(account.credential_id),
        title="Заголовок",
        text="Текст",
    )


def _automatic(account: FacebookAccount) -> AutomaticDeliveryRequest:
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
        source_url="https://example.org/article",
        tags=("#Engineering", "#Research"),
    )


def _post(text: str) -> dict[str, object]:
    return {
        "id": _POST_ID,
        "from": {"id": _PAGE_ID},
        "message": text,
        "created_time": _CREATED.isoformat(),
        "is_published": True,
    }


@pytest.mark.parametrize("caption_field", [None, "post", "photo"])
async def test_release_and_read_back(
    facebook: tuple[FacebookPublisher, FacebookAccount, AsyncMock, AsyncMock, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    caption_field: str | None,
) -> None:
    adapter, account, vault, session, storage = facebook
    request = _automatic(account)
    rendered = "Заголовок\n\nТекст\n\nhttps://example.org/article\n\n#Engineering #Research"
    fake_post = _post(rendered)
    payload: dict[str, object] = {"id": _POST_ID}
    photo: tuple[bytes, str] | None = None
    if caption_field:
        buffer = BytesIO()
        Image.new("RGB", (8, 8), "blue").save(buffer, format="PNG")
        content = buffer.getvalue()
        draft_image = DraftImage(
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
        storage.get.return_value = content
        session.get.return_value = draft_image
        request = replace(request, image=image_view(draft_image))
        photo = content, "image/png"
        payload = {"post_id": _POST_ID, "id": _PHOTO_ID}
        fake_post["attachments"] = {
            "data": [{"media_type": "photo", "type": "photo", "target": {"id": _PHOTO_ID}}],
        }

    replies = [payload, fake_post]
    if caption_field == "photo":
        fake_post.pop("message")
        replies.append({"id": _PHOTO_ID, "from": {"id": _PAGE_ID}, "name": rendered})
    call = AsyncMock(side_effect=replies)
    monkeypatch.setattr(publisher, "facebook_graph", call)
    assert adapter.supports_content(request)
    assert preview_format(request).text == rendered
    sent = await adapter.publish(request)
    assert sent.state == "accepted"
    assert sent.provider_post_id is None
    expected_post = (
        (f"/{_PAGE_ID}/photos", {"caption": rendered})
        if caption_field
        else (f"/{_PAGE_ID}/feed", {"message": rendered})
    )
    assert call.await_args_list[0].args == ("POST", expected_post[0], _TOKEN)
    assert call.await_args_list[0].kwargs == {"data": expected_post[1], "photo": photo}
    verified = await adapter.lookup(request, sent.provider_reference)
    assert (verified.state, verified.provider_post_id, verified.published_at) == (
        "published",
        _POST_ID,
        _CREATED,
    )
    assert call.await_args_list[1].args == ("GET", f"/{_POST_ID}", _TOKEN)
    assert vault.resolve.await_args.args[1:] == (account.credential_id, account.scope)
    if caption_field:
        storage.get.assert_awaited_once_with(draft_image.object_key, draft_image.size)
    if caption_field == "photo":
        assert call.await_args_list[2].args == ("GET", f"/{_PHOTO_ID}", _TOKEN)


@pytest.mark.parametrize(
    ("error", "state", "reason"),
    [
        (FacebookGraphError(400, code=190), "absent", "authentication"),
        (FacebookGraphError(403, code=200), "absent", "permission"),
        (FacebookGraphError(400, code=100), "absent", "invalid_post"),
        (FacebookGraphError(429), "absent", "rate_limited"),
        (FacebookGraphError(400, code=4, transient=True), "absent", "rate_limited"),
        (FacebookGraphError(400, code=2, transient=True), "unknown", None),
        (FacebookGraphError(400, code=506), "unknown", None),
        (FacebookGraphError(503, code=190), "unknown", None),
        (ExternalRequestError("timeout"), "unknown", None),
        (ExternalRequestError("credential_unavailable"), "absent", "credential_unavailable"),
    ],
)
async def test_confirmed_refusals_and_ambiguous_posts(
    facebook: tuple[FacebookPublisher, FacebookAccount, AsyncMock, AsyncMock, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    state: str,
    reason: str | None,
) -> None:
    adapter, account, *_ = facebook
    request = _control(account)
    post = AsyncMock(side_effect=error)
    monkeypatch.setattr(publisher, "facebook_graph", post)
    result = await adapter.publish(request)
    assert (result.state, result.rejection, result.provider_reference) == (state, reason, None)
    post.assert_awaited_once()
    assert (await adapter.lookup(request, None)).state == "unknown"
    post.assert_awaited_once()


async def test_reject_wrong_destination_credentials_and_mismatched_receipt(
    facebook: tuple[FacebookPublisher, FacebookAccount, AsyncMock, AsyncMock, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, account, vault, *_ = facebook
    request = _control(account)
    call = AsyncMock()
    monkeypatch.setattr(publisher, "facebook_graph", call)
    assert (
        await adapter.publish(replace(request, destination_url="https://facebook.com/499"))
    ).state == "unknown"
    assert (await adapter.lookup(request, f"facebook:v1:{uuid4()}:{_POST_ID}:-")).state == "unknown"
    assert (
        await adapter.lookup(request, f"facebook:v1:{request.attempt_id}:499_2021:-")
    ).state == "unknown"
    vault.resolve.side_effect = CredentialUnavailable()
    assert (await adapter.publish(request)).rejection == "credential_unavailable"
    call.assert_not_awaited()


@pytest.mark.parametrize(
    "changes",
    [
        {"from": {"id": "7842"}},
        {"message": "Другой пост"},
        {"is_published": False},
        {"attachments": {"data": [{"type": "photo", "target": {"id": _PHOTO_ID}}]}},
    ],
)
async def test_matching_text_id_alone_does_not_confirm_delivery(
    facebook: tuple[FacebookPublisher, FacebookAccount, AsyncMock, AsyncMock, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, object],
) -> None:
    adapter, account, *_ = facebook
    request = _control(account)
    call = AsyncMock(return_value=_post("Заголовок\n\nТекст") | changes)
    monkeypatch.setattr(publisher, "facebook_graph", call)
    receipt = f"facebook:v1:{request.attempt_id}:{_POST_ID}:-"
    checked = await adapter.lookup(request, receipt)
    assert checked.state == "unknown"
    assert checked.provider_reference == receipt
    call.assert_awaited_once()


async def test_manual_link_uses_only_api_and_reservation_window(
    facebook: tuple[FacebookPublisher, FacebookAccount, AsyncMock, AsyncMock, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, account, *_ = facebook
    request = _automatic(account)
    feed = {"data": [{"id": _POST_ID, "permalink_url": _POST_URL}]}
    post = _post(preview_format(request).text)
    call = AsyncMock(side_effect=(feed, post, feed, post))
    monkeypatch.setattr(publisher, "facebook_graph", call)
    inherited_link = "https://facebook.com.example/1042/posts/pfbidSomePost"
    assert (
        await adapter.verify_publication_url(request, inherited_link, reserved_at=_CREATED)
    ).state == "unknown"
    call.assert_not_awaited()
    verified = await adapter.verify_publication_url(
        request, _POST_URL + "?mibextid=fixture", reserved_at=_CREATED
    )
    assert (verified.state, verified.provider_post_id) == ("published", _POST_ID)
    assert call.await_args_list[0].args == ("GET", f"/{_PAGE_ID}/feed", _TOKEN)
    assert call.await_args_list[1].args == ("GET", f"/{_POST_ID}", _TOKEN)
    too_old = await adapter.verify_publication_url(
        request, _POST_URL, reserved_at=_CREATED + timedelta(minutes=3)
    )
    assert too_old.state == "unknown"
    assert too_old.provider_reference is None


def test_facebook_measures_full_visible_text(
    facebook: tuple[FacebookPublisher, FacebookAccount, AsyncMock, AsyncMock, AsyncMock],
) -> None:
    adapter, account, *_ = facebook
    request = replace(
        _automatic(account), title=None, source_url=None, tags=(), text="й" * 62_999 + "😀"
    )
    boundary = preview_format(request)
    assert (boundary.used, boundary.maximum, boundary.unit) == (
        63_000,
        TEXT_LIMIT.maximum,
        "code_points",
    )
    assert adapter.supports_content(request)
    assert not adapter.supports_content(replace(request, tags=("#Engineering",)))
    assert not adapter.supports_content(replace(request, source_attribution="forward"))
