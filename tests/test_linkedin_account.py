import json
from uuid import uuid4

import pytest
from pydantic import JsonValue, SecretStr
from test_external_egress import Wire, response
from test_external_egress import wire as wire

from aelev_media_engine.adapters.linkedin.account import (
    LinkedInAccount,
    canonical_linkedin_organization_url,
    discover_linkedin_organization,
)
from aelev_media_engine.adapters.linkedin.transport import linkedin_request, linkedin_upload
from aelev_media_engine.security.egress import ExternalRequestError

_TOKEN = SecretStr("linkedin-fixture.access-token")
_COMPANY = "https://www.linkedin.com/company/example-news"
_ORG = "urn:li:organization:12345"
_POST = "urn:li:share:123456"
_UPLOAD = "https://www.linkedin.com/dms-uploads/C4E10Gene/uploaded-image/0?ut=example"
_JSON = b"Content-Type: application/json; charset=utf-8"


def _json(body: JsonValue) -> bytes:
    return response(200, json.dumps(body).encode(), _JSON)


def _authorization(
    organization: str, *, action: str = "ORGANIC_SHARE_CREATE", approved: bool = True
) -> dict[str, JsonValue]:
    return {
        "organization": organization,
        "action": {"OrganizationContentAuthorizationAction": {"actionType": action}},
        "status": {
            (
                "com.linkedin.organization.Approved"
                if approved
                else "com.linkedin.organization.Denied"
            ): {}
        },
    }


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://linkedin.com/company/Example-News/", _COMPANY),
        ("https://de.linkedin.com/company/example-news?trk=fixture", _COMPANY),
        ("https://www.linkedin.com/company/example-news?originalSubdomain=de", _COMPANY),
        ("https://www.linkedin.com/company/12345", "https://www.linkedin.com/company/12345"),
        ("https://www.linkedin.com/company/00012345", None),
        ("https://www.linkedin.com/company/example-news#other", None),
        ("https://www.linkedin.com/in/example-news/", None),
        ("https://www.linkedin.com/company/example-news/posts/123", None),
        ("https://www.linkedin.com.evil.test/company/example-news", None),
        ("https://www.linkedin.com@example.test/company/example-news", None),
        ("https://www.linkedin.com:443/company/example-news", None),
    ],
)
def test_canonical_organization_url(url: str, expected: str | None) -> None:
    assert canonical_linkedin_organization_url(url) == expected


def test_account_scope_binds_company_id_and_url() -> None:
    key = uuid4()
    account = LinkedInAccount(key, _COMPANY, "12345")
    assert account.author == _ORG
    assert account.scope.operation == "publish"
    assert account.scope != LinkedInAccount(key, _COMPANY, "12346").scope
    assert (
        account.scope
        != LinkedInAccount(key, "https://www.linkedin.com/company/12345", "12345").scope
    )
    with pytest.raises(ValueError):
        LinkedInAccount(key, "https://www.linkedin.com/company/12345", "12346")


async def test_organization_token_must_prove_exact_company_and_post_read_access(wire: Wire) -> None:
    wire.responses.extend(
        [
            _json({"elements": [{"id": 12345, "vanityName": "example-news"}]}),
            _json({"elements": [{"elements": [_authorization(_ORG)]}]}),
            _json({"elements": []}),
        ]
    )

    assert await discover_linkedin_organization(_COMPANY, _TOKEN) == "12345"
    assert wire.resolutions == [("api.linkedin.com", 443)] * 3
    lookup, authorization, posts = [bytes(stream.request) for stream in wire.streams]
    assert b"GET /rest/organizations?q=vanityName&vanityName=example-news " in lookup
    assert b"GET /rest/organizationAuthorizations?bq=authorizationActionsAndImpersonator" in (
        authorization
    )
    assert b"x-restli-method: BATCH_FINDER" in authorization
    assert b"GET /rest/posts?author=urn%3Ali%3Aorganization%3A12345&q=author&count=1 " in posts
    for stream in wire.streams:
        assert stream.tls_hostname == "api.linkedin.com"
        assert b"authorization: Bearer linkedin-fixture.access-token" in stream.request
        assert b"linkedin-version: 202611" in stream.request
        assert b"x-restli-protocol-version: 2.0.0" in stream.request


@pytest.mark.parametrize(
    "entry",
    [
        _authorization("urn:li:organization:999"),
        _authorization(_ORG, action="ORGANIC_SHARE_VIEW_AS_AUTHOR"),
        _authorization(_ORG, approved=False),
    ],
)
async def test_wrong_organization_or_permission_rejects_token(
    wire: Wire, entry: dict[str, JsonValue]
) -> None:
    wire.responses.extend(
        [
            _json({"results": {"12345": {"id": 12345}}}),
            _json({"elements": [{"elements": [entry]}]}),
        ]
    )
    with pytest.raises(ValueError, match="не подтвердил право публиковать"):
        await discover_linkedin_organization("https://www.linkedin.com/company/12345", _TOKEN)
    assert len(wire.streams) == 2
    assert b"GET /rest/organizationsLookup?ids=List(12345) " in wire.streams[0].request


async def test_organization_name_requires_exact_match(wire: Wire) -> None:
    wire.responses.append(_json({"elements": [{"id": 12345, "vanityName": "other"}]}))
    with pytest.raises(ValueError, match="не подтвердил адрес"):
        await discover_linkedin_organization(_COMPANY, _TOKEN)
    assert len(wire.streams) == 1


async def test_post_read_permission_is_required(wire: Wire) -> None:
    wire.responses.extend(
        [
            _json({"elements": [{"id": 12345, "vanityName": "example-news"}]}),
            _json({"elements": [{"elements": [_authorization(_ORG)]}]}),
            response(403, b"", b"Content-Type: text/plain"),
        ]
    )
    with pytest.raises(ValueError, match="Проверьте токен LinkedIn"):
        await discover_linkedin_organization(_COMPANY, _TOKEN)


async def test_authorization_pagination_constructs_next_request_at_linkedin(wire: Wire) -> None:
    wire.responses.extend(
        [
            _json({"elements": [{"id": 12345, "vanityName": "example-news"}]}),
            _json(
                {
                    "elements": [
                        {
                            "elements": [_authorization("urn:li:organization:999")],
                            "paging": {
                                "count": 10,
                                "links": [{"rel": "next", "href": "https://example.test/replay"}],
                            },
                        }
                    ]
                }
            ),
            _json({"elements": [{"elements": [_authorization(_ORG)]}]}),
            _json({"elements": []}),
        ]
    )
    assert await discover_linkedin_organization(_COMPANY, _TOKEN) == "12345"
    assert wire.resolutions == [("api.linkedin.com", 443)] * 4
    assert b"&start=10&count=100 " in wire.streams[2].request


async def test_create_post_receipt_is_a_single_urn_from_restli_header(wire: Wire) -> None:
    wire.responses.append(response(201, b"", b"X-Restli-Id: urn%3Ali%3Ashare%3A123456"))
    result = await linkedin_request("POST", "/rest/posts", _TOKEN, data={"author": _ORG})
    assert result.status_code == 201
    assert result.headers == {"x-restli-id": _POST}
    assert bytes(wire.streams[0].request).split(b"\r\n\r\n", 1)[1] == (
        b'{"author":"urn:li:organization:12345"}'
    )
    assert _TOKEN.get_secret_value() not in repr(result)


async def test_http_refusal_exposes_status_and_retry_after_only(wire: Wire) -> None:
    wire.responses.append(response(429, b"rate limit", b"Retry-After: 45"))
    result = await linkedin_request("POST", "/rest/posts", _TOKEN, data={"author": _ORG})
    assert result.status_code == 429 and result.body == b""
    assert result.headers == {"retry-after": "45"}


async def test_image_upload_uses_binary_put_at_exact_provider_origin(wire: Wire) -> None:
    wire.responses.append(response(201, b""))
    result = await linkedin_upload(_UPLOAD, _TOKEN, b"fixture-png", "image/png")
    assert result.status_code == 201
    assert result.url == _UPLOAD.partition("?")[0]
    assert wire.resolutions == [("www.linkedin.com", 443)]
    request = bytes(wire.streams[0].request)
    assert request.startswith(b"PUT /dms-uploads/C4E10Gene/uploaded-image/0?ut=example ")
    assert b"authorization: Bearer linkedin-fixture.access-token" in request
    assert b"content-type: image/png" in request
    assert request.split(b"\r\n\r\n", 1)[1] == b"fixture-png"


@pytest.mark.parametrize(
    "rejected",
    [
        "https://www.linkedin.com.evil.test/dms-uploads/C4E10Gene/uploaded-image/0?ut=token",
        "https://www.linkedin.com:444/dms-uploads/C4E10Gene/uploaded-image/0?ut=token",
        "https://www.linkedin.com/dms-uploads/../uploaded-image/0?ut=token",
        "https://www.linkedin.com/dms-uploads/C4E10Gene/uploadedVideo/0?ut=token",
        "https://www.linkedin.com/dms-uploads/C4E10Gene/uploaded-image/0",
    ],
)
async def test_image_upload_refuses_unverified_target(wire: Wire, rejected: str) -> None:
    with pytest.raises(ExternalRequestError, match="invalid_publication_request"):
        await linkedin_upload(rejected, _TOKEN, b"fixture-png", "image/png")
    assert not wire.resolutions


async def test_post_transport_refuses_redirect_without_forwarding_token(wire: Wire) -> None:
    wire.responses.append(response(307, b"", b"Location: https://example.test/next"))
    with pytest.raises(ExternalRequestError, match="too_many_redirects"):
        await linkedin_request("POST", "/rest/posts", _TOKEN, data={"author": _ORG})
    assert wire.resolutions == [("api.linkedin.com", 443)]


async def test_rest_api_rejects_unknown_paths_and_header_injection(wire: Wire) -> None:
    for path in (
        "/rest/posts/urn%3Ali%3Ashare%3A123?access_token=unexpected",
        "/rest/posts?author=urn%3Ali%3Aperson%3A123&q=author&count=1",
        "/v2/me",
    ):
        with pytest.raises(ExternalRequestError, match="invalid_publication_request"):
            await linkedin_request("GET", path, _TOKEN)
    with pytest.raises(ExternalRequestError, match="credential_unavailable"):
        await linkedin_request(
            "POST", "/rest/posts", SecretStr("invalid\r\nsecret-token"), data={"author": _ORG}
        )
    assert not wire.resolutions
