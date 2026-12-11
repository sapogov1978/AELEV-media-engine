from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import async_sessionmaker

from aelev_media_engine.adapters.reddit.account import RedditAccount
from aelev_media_engine.adapters.reddit.formatting import (
    preview_format,
    render_publication,
    validate_control,
)
from aelev_media_engine.adapters.reddit.publisher import RedditPublisher, publication_receipt
from aelev_media_engine.adapters.reddit.transport import RedditError
from aelev_media_engine.editorial.image_api import DraftImageView
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import ControlDeliveryRequest
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.egress import ExternalRequestError

_COMMUNITY_URL = "https://www.reddit.com/r/example"
_COMMUNITY = "example"
_COMMUNITY_ID = "t5_testing"
_BRIDGE = "https://example-app-testing-external.devvit.net"
_FULLNAME = "t3_example123"
_PERMALINK = "https://www.reddit.com/r/example/comments/example123/title/"
_INSTANT = datetime(2026, 12, 11, 12, tzinfo=UTC)
_REQUEST_PATH = "aelev_media_engine.adapters.reddit.publisher.authorized_request"


def _account(*, flair: str | None = None) -> RedditAccount:
    return RedditAccount(
        credential_id=uuid4(),
        community_url=_COMMUNITY_URL,
        community_name=_COMMUNITY,
        community_id=_COMMUNITY_ID,
        installation_url=_BRIDGE,
        flair=flair,
    )


def _publisher(account: RedditAccount) -> RedditPublisher:
    return RedditPublisher(
        account,
        CredentialVault({"test": b"test" * 8}, "test"),
        async_sessionmaker(),
    )


def _draft(account: RedditAccount) -> AutomaticDeliveryRequest:
    return AutomaticDeliveryRequest(
        attempt_id=uuid4(),
        route_id=uuid4(),
        destination_id=uuid4(),
        destination_url=account.community_url,
        language=Language("ru"),
        credential_ref=str(account.credential_id),
        title="Заголовок",
        text="Текст поста",
        source_url="https://example.org/a(b)?a=b&c=d",
        source_attribution="link",
        tags=("#пример",),
    )


def _reply(state: str, **overrides: JsonValue) -> dict[str, JsonValue]:
    payload: dict[str, JsonValue] = {
        "community": _COMMUNITY,
        "community_id": _COMMUNITY_ID,
        "state": state,
    }
    return payload | overrides


def _published(**overrides: JsonValue) -> dict[str, JsonValue]:
    values: dict[str, JsonValue] = {
        "post_id": _FULLNAME,
        "published_at": _INSTANT.isoformat(),
    }
    return _reply("published", **(values | overrides))


def test_reddit_measures_title_and_text_independently() -> None:
    draft = replace(_draft(_account()), source_url=None, tags=())
    assert preview_format(replace(draft, title="a" * 300, text="b" * 40_000)).used == 40_000
    title_over = replace(draft, title="某" * 301)
    assert preview_format(title_over).used == 301
    assert preview_format(title_over).maximum == 300
    with pytest.raises(ValueError, match="более 300"):
        render_publication(title_over)
    with pytest.raises(ValueError, match="более 40000"):
        render_publication(replace(draft, text="a" * 40_001))
    with pytest.raises(ValueError, match="заголовок"):
        validate_control(None, "Текст")
    with pytest.raises(ValueError, match="заголовок"):
        validate_control("Первая строка\u2028Вторая строка", "Текст")
    with pytest.raises(ValueError, match="ссылку"):
        render_publication(replace(draft, source_attribution="forward"))


@pytest.mark.asyncio
async def test_reddit_submits_bound_text_and_binds_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account(flair="News")
    publisher = _publisher(account)
    draft = _draft(account)
    rendered_title, rendered_body = render_publication(draft)
    expected = {
        "attempt_id": str(draft.attempt_id),
        "title": rendered_title,
        "body": rendered_body,
    }
    assert rendered_body == "Текст поста\n\n<https://example.org/a(b)?a=b&c=d>\n\n#пример"
    reddit = AsyncMock(side_effect=(_reply("accepted", post_id=_FULLNAME), _published()))
    monkeypatch.setattr(_REQUEST_PATH, reddit)

    denied = replace(draft, destination_url="https://www.reddit.com/r/other/")
    assert (await publisher.publish(denied)).state == "unknown"
    assert (await publisher.publish(replace(draft, credential_ref=str(uuid4())))).state == "unknown"
    assert reddit.await_count == 0
    accepted = await publisher.publish(draft)
    assert accepted.state == "accepted"
    assert publication_receipt(draft.attempt_id, accepted.provider_reference) == _FULLNAME
    other = replace(draft, attempt_id=uuid4())
    assert (await publisher.lookup(other, accepted.provider_reference)).state == "unknown"
    posted = await publisher.lookup(draft, accepted.provider_reference)
    assert (posted.state, posted.provider_post_id, posted.published_at) == (
        "published",
        _FULLNAME,
        _INSTANT,
    )
    assert [call.args[-2:] for call in reddit.await_args_list] == [
        ("publish", expected),
        ("lookup", expected | {"post_id": _FULLNAME}),
    ]


@pytest.mark.asyncio
async def test_reddit_reconciles_lost_reply_by_attempt_without_sending_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account()
    publisher = _publisher(account)
    draft = _draft(account)
    reddit = AsyncMock(side_effect=(ExternalRequestError("timeout"), _published()))
    monkeypatch.setattr(_REQUEST_PATH, reddit)

    after_timeout = await publisher.publish(draft)
    assert (after_timeout.state, after_timeout.provider_reference) == ("unknown", None)
    after_lookup = await publisher.lookup(draft, None)
    assert (after_lookup.state, after_lookup.provider_post_id) == ("published", _FULLNAME)
    sent, looked_up = (call.args[-2:] for call in reddit.await_args_list)
    assert sent[0] == "publish" and looked_up[0] == "lookup"
    assert sent[1] == looked_up[1]
    assert "post_id" not in looked_up[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "state", "reason"),
    [
        (RedditError(503), "unknown", None),
        (RedditError(401), "absent", "authentication"),
        (RedditError(403), "absent", "permission"),
        (RedditError(429, retry_at=_INSTANT), "absent", "rate_limited"),
        (CredentialUnavailable(), "absent", "credential_unavailable"),
        (_reply("refused", reason="permission"), "absent", "permission"),
        (_reply("refused", reason="rate_limited"), "absent", "rate_limited"),
        (_reply("refused", reason="invalid_post", post_id=_FULLNAME), "unknown", None),
        (_reply("refused", reason="unknown"), "unknown", None),
        (ExternalRequestError("credential_scope"), "unknown", None),
        (_reply("accepted", post_id="not-a-reddit-id"), "unknown", None),
    ],
)
async def test_reddit_retries_only_explicit_gateway_or_bridge_refusals(
    monkeypatch: pytest.MonkeyPatch, result: object, state: str, reason: str | None
) -> None:
    account = _account()
    publisher = _publisher(account)
    reddit = AsyncMock(side_effect=(result,))
    monkeypatch.setattr(_REQUEST_PATH, reddit)
    request = ControlDeliveryRequest(
        attempt_id=uuid4(),
        route_id=uuid4(),
        destination_url=account.community_url,
        language=Language("ru"),
        credential_ref=str(account.credential_id),
        title="Проверка",
        text="Контрольный пост",
    )
    response = await publisher.publish(request)
    assert (response.state, response.rejection) == (state, reason)
    if isinstance(result, RedditError):
        assert response.retry_at == result.retry_at
    assert reddit.await_count == 1


@pytest.mark.asyncio
async def test_reddit_stops_before_submit_on_unsupported_formats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account()
    publisher = _publisher(account)
    draft = _draft(account)
    photo = DraftImageView(
        id=uuid4(),
        media_type="image/png",
        size=1024,
        sha256="a" * 64,
        url="/test.png",
    )
    with_photo = replace(draft, image=photo)
    reddit = AsyncMock()
    monkeypatch.setattr(_REQUEST_PATH, reddit)
    assert not publisher.supports_content(with_photo)
    assert (await publisher.publish(with_photo)).rejection == "invalid_post"
    assert reddit.await_count == 0


@pytest.mark.asyncio
async def test_reddit_permalink_verification_checks_recent_matching_bridge_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account()
    publisher = _publisher(account)
    draft = _draft(account)
    reddit = AsyncMock(
        side_effect=(
            _reply("unknown", post_id=_FULLNAME),
            ExternalRequestError("credential_scope"),
            _published(post_id="t3_other"),
            _published(published_at=(_INSTANT - timedelta(minutes=5)).isoformat()),
            _published(published_at="2026-12-11T12:00:00"),
            _published(),
        )
    )
    monkeypatch.setattr(_REQUEST_PATH, reddit)
    for invalid in (
        _PERMALINK.replace("www.reddit.com", "www.reddit.com.example.org"),
        _PERMALINK.replace("/r/example/", "/r/other/"),
        _PERMALINK + "comment/",
    ):
        assert (
            await publisher.verify_publication_url(draft, invalid, reserved_at=_INSTANT)
        ).state == "unknown"
    assert reddit.await_count == 0
    for _ in range(5):
        result = await publisher.verify_publication_url(draft, _PERMALINK, reserved_at=_INSTANT)
        assert (result.state, result.provider_reference) == ("unknown", None)
    assert (
        await publisher.verify_publication_url(draft, _PERMALINK, reserved_at=_INSTANT)
    ).state == "published"
    for call in reddit.await_args_list:
        operation, payload = call.args[-2:]
        assert operation == "lookup"
        assert payload["reserved_at"] == _INSTANT.isoformat()
        assert payload["post_id"] == _FULLNAME
