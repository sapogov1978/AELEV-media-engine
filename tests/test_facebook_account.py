import ipaddress
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpcore
import pytest
from pydantic import SecretStr

from aelev_media_engine.adapters.facebook import account, transport
from aelev_media_engine.adapters.facebook.account import (
    FacebookAccount,
    canonical_facebook_page_url,
    discover_facebook_page,
)
from aelev_media_engine.adapters.facebook.transport import FacebookGraphError, facebook_graph
from aelev_media_engine.security import egress
from aelev_media_engine.security.egress import ExternalRequestError

_TOKEN = SecretStr("test_Facebook_Page_123")
_PAGE = "https://www.facebook.com/editorial.test"


@pytest.mark.parametrize(
    ("value", "expected"),
    (
        ("https://m.facebook.com/Editorial.Test/?mibextid=abc", _PAGE),
        ("https://facebook.com/profile.php?id=123&ref=links", "https://www.facebook.com/123"),
        ("https://facebook.com/123", "https://www.facebook.com/123"),
        ("https://www.facebook.com/Editorial.Test/posts/42", None),
        ("https://facebook.com/profile.php?id=123&id=321", None),
        ("https://facebook.com/groups/123", None),
        ("https://facebook.com.evil.example/Editorial.Test", None),
        ("https://facebook.com@evil.example/Editorial.Test", None),
        ("https://facebooK.com/Editorial.Test", None),
    ),
)
def test_facebook_page_addresses(value: str, expected: str | None) -> None:
    assert canonical_facebook_page_url(value) == expected


@pytest.mark.parametrize(
    ("address", "profile", "error"),
    (
        (_PAGE, {"id": "123", "category": "News", "username": "Editorial.Test"}, None),
        (_PAGE, {"id": "123", "category": "News", "link": _PAGE}, None),
        ("https://www.facebook.com/123", {"id": "123", "category": "News"}, None),
        (_PAGE, {"id": "123", "category": "News", "username": "another.page"}, "другой странице"),
        (_PAGE, {"id": "123", "username": "Editorial.Test"}, "Вставьте токен страницы"),
        (
            _PAGE,
            {"id": "123", "category": "News", "username": "Editorial.Test", "can_post": False},
            "не разрешает публикацию",
        ),
        (
            "https://www.facebook.com/999",
            {"id": "123", "category": "News", "username": "Editorial.Test"},
            "другой странице",
        ),
    ),
)
async def test_token_owner_is_the_configured_page(
    monkeypatch: pytest.MonkeyPatch,
    address: str,
    profile: dict[str, str | bool],
    error: str | None,
) -> None:
    async def me(
        method: str, path: str, token: SecretStr, *, params: dict[str, str]
    ) -> dict[str, str | bool]:
        assert (method, path, token) == ("GET", "/me", _TOKEN)
        assert "category" in params["fields"].split(",")
        return profile

    monkeypatch.setattr(account, "facebook_graph", me)
    if error is None:
        assert await discover_facebook_page(address, _TOKEN) == "123"
    else:
        with pytest.raises(ValueError, match=error):
            await discover_facebook_page(address, _TOKEN)


def test_facebook_account_scope_is_bound_to_the_page() -> None:
    credential = uuid4()
    binding = FacebookAccount(credential, _PAGE, "123")
    assert binding.scope.provider == "facebook" and binding.scope.operation == "publish"
    assert binding.scope == FacebookAccount(uuid4(), _PAGE, "123").scope
    assert binding.scope != FacebookAccount(credential, _PAGE, "999").scope
    with pytest.raises(ValueError, match="отличается"):
        FacebookAccount(credential, "https://www.facebook.com/123", "999")


def _mock_graph(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int,
    payload: dict[str, object],
    headers: list[tuple[bytes, bytes]] | None = None,
) -> list[dict[str, object]]:
    attempts: list[dict[str, object]] = []
    pinned = (ipaddress.ip_address("93.184.215.14"),)

    async def addresses(endpoint: egress._Endpoint) -> tuple[egress.IPAddress, ...]:
        assert endpoint.host == "graph.facebook.com" and endpoint.port == 443
        return pinned

    @asynccontextmanager
    async def exchange(
        endpoint: egress._Endpoint, ips: tuple[egress.IPAddress, ...], **options: object
    ) -> AsyncIterator[httpcore.Response]:
        assert ips == pinned
        attempts.append(options)
        yield httpcore.Response(
            status,
            headers=[(b"content-type", b"application/json"), *(headers or [])],
            content=json.dumps(payload).encode(),
        )

    monkeypatch.setattr(egress, "_addresses", addresses)
    monkeypatch.setattr(egress, "_pinned_exchange", exchange)
    return attempts


async def test_facebook_photo_uses_fixed_origin_and_bounded_multipart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = _mock_graph(monkeypatch, status=200, payload={"id": "321", "post_id": "123_456"})
    result = await facebook_graph(
        "POST", "/123/photos", _TOKEN, data={"caption": "Фото"}, photo=(b"image-bytes", "image/png")
    )
    assert result["post_id"] == "123_456"
    request = attempts[0]
    assert request["url"] == "https://graph.facebook.com/v27.0/123/photos"
    headers = request["headers"]
    assert isinstance(headers, dict)
    assert headers["authorization"] == "Bearer " + _TOKEN.get_secret_value()
    assert headers["content-type"].startswith("multipart/form-data; boundary=")
    body = request["content"]
    assert isinstance(body, bytes)
    assert headers["content-length"] == str(len(body))
    assert b'name="source"; filename="image.png"' in body
    assert b"image-bytes" in body and "Фото".encode() in body
    assert _TOKEN.get_secret_value().encode() not in body

    with pytest.raises(ExternalRequestError):
        await facebook_graph("GET", "//evil.example/123", _TOKEN)
    with pytest.raises(ExternalRequestError):
        await facebook_graph("GET", "/123", _TOKEN, params={"access_token": "other"})
    with pytest.raises(ExternalRequestError):
        await facebook_graph(
            "POST", "/123/photos", _TOKEN, data={"caption": "Фото"}, photo=(b"", "image/png")
        )
    assert len(attempts) == 1


async def test_graph_rate_limit_exposes_only_codes_and_retry_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 11, tzinfo=UTC)
    monkeypatch.setattr(transport, "utc_now", lambda: now)
    _mock_graph(
        monkeypatch,
        status=429,
        payload={"error": {"message": "Private provider detail", "code": 4, "error_subcode": 7}},
        headers=[(b"retry-after", b"90")],
    )
    with pytest.raises(FacebookGraphError) as caught:
        await facebook_graph("POST", "/123/feed", _TOKEN, data={"message": "Текст"})
    error = caught.value
    assert (error.status_code, error.code, error.subcode) == (429, 4, 7)
    assert error.retry_at == now + timedelta(seconds=90)
    assert str(error) == "facebook_graph_error"


async def test_facebook_feed_keeps_long_unicode_text_within_wire_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = _mock_graph(monkeypatch, status=200, payload={"id": "123_456"})
    message = "🧪" * 63_000
    assert await facebook_graph("POST", "/123/feed", _TOKEN, data={"message": message}) == {
        "id": "123_456"
    }
    body = attempts[0]["content"]
    assert isinstance(body, bytes) and len(body) <= egress._MAX_PUBLICATION_BYTES
    assert json.loads(body) == {"message": message}


@pytest.mark.parametrize(
    ("status", "code"), ((302, "too_many_redirects"), (503, "unsupported_response"))
)
async def test_facebook_ambiguous_post_result_is_never_a_confirmed_error(
    monkeypatch: pytest.MonkeyPatch, status: int, code: str
) -> None:
    attempts = _mock_graph(
        monkeypatch,
        status=status,
        payload={"error": {"code": 190}},
        headers=[(b"location", b"https://evil.example/")],
    )
    with pytest.raises(ExternalRequestError, match=code):
        await facebook_graph("POST", "/123/feed", _TOKEN, data={"message": "Текст"})
    assert len(attempts) == 1
