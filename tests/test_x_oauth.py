import base64
import hashlib
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_external_egress import Wire
from test_external_egress import wire as wire
from test_publication_targets import _register
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login
from test_security_api import client as client
from test_security_api import web_app as web_app
from test_telegram_publication_runtime import vault_settings as vault_settings
from test_x_accounts import _identity, _refresh, _reply

from aelev_media_engine.adapters.x.account import XAccount, access_reference
from aelev_media_engine.publication.models import PublicationAccountBinding
from aelev_media_engine.security.credentials import CredentialUnavailable, CredentialVault
from aelev_media_engine.security.models import Credential

pytestmark = pytest.mark.postgres

_BASE = "/api/v1/channels/x/oauth"
_ORIGIN = "https://editor.test"
_SECRET = "fixture-confidential-client-secret"


async def _setup(client: AsyncClient, *, separate: bool = False) -> str:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(
        client,
        {
            "name": "X fixture",
            "credential_mode": "separate" if separate else "shared",
            "destinations": [
                {"language": "ru", "url": "https://x.com/demo"},
                {"language": "en", "enabled": False},
                {"language": "sr-Latn", "enabled": False},
            ],
        },
    )
    return str(platform["id"])


@pytest.mark.parametrize("separate", [True, False])
async def test_oauth_button_binds_profile_for_selected_scope(
    client: AsyncClient,
    web_app: FastAPI,
    vault_settings: None,
    wire: Wire,
    database_sessions: async_sessionmaker[AsyncSession],
    separate: bool,
) -> None:
    platform = await _setup(client, separate=separate)
    options = {"client_id": "client", "platform_id": platform, "expected_version": 1}
    if separate:
        options["language"] = "ru"
    else:
        options["client_secret"] = _SECRET
    headers = {"origin": _ORIGIN, **csrf(client)}
    start = await client.post(_BASE + "/start", headers=headers, json=options)
    assert start.status_code == 200 and _SECRET not in start.text
    url = urlsplit(start.json()["authorization_url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "x.com", "/i/oauth2/authorize")
    params = parse_qs(url.query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["redirect_uri"] == [_ORIGIN + _BASE + "/callback"]
    state = params["state"][0]
    async with database_sessions() as session:
        row = await session.get(Credential, UUID(state))
        assert row and row.ciphertext and _SECRET.encode() not in row.ciphertext
    callback = await client.get(
        _BASE + "/callback", params={"code": "fixture-code", "state": state}
    )
    assert callback.status_code == 200 and "fixture-code" not in callback.text
    assert callback.headers["referrer-policy"] == "no-referrer"
    assert (await client.get("/manage/assets/oauth-return.js")).status_code == 200
    body = {"state": state, "code": "fixture-code"}
    async with AsyncClient(transport=ASGITransport(app=web_app), base_url=_ORIGIN) as other:
        await login(other, "owner", _OWNER_PASSWORD)
        refused = await other.post(
            _BASE + "/finish", headers={"origin": _ORIGIN, **csrf(other)}, json=body
        )
        assert refused.status_code == 409
    assert (
        await client.post(_BASE + "/finish", headers={"origin": _ORIGIN}, json=body)
    ).status_code == 403
    assert not wire.streams
    token_grant = _refresh("fixture-access", "fixture-grant")
    if separate:
        # X returned all text permissions and omitted the optional media scope.
        token_grant = _reply(
            {
                "access_token": "fixture-access",
                "refresh_token": "fixture-grant",
                "expires_in": 7200,
                "scope": "users.read tweet.read tweet.write offline.access",
                "token_type": "bearer",
            }
        )
    wire.responses.extend([token_grant, _identity()])
    finish = await client.post(_BASE + "/finish", headers=headers, json=body)
    assert finish.status_code == 204, finish.text
    assert len(wire.streams) == 2
    request = bytes(wire.streams[0].request)
    posted = parse_qs(request.split(b"\r\n\r\n", 1)[1].decode("ascii"))
    digest = hashlib.sha256(posted["code_verifier"][0].encode("ascii")).digest()
    assert params["code_challenge"] == [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()]
    assert posted["code"] == ["fixture-code"] and posted["grant_type"] == ["authorization_code"]
    if separate:
        assert posted["client_id"] == ["client"] and b"Authorization: Basic" not in request
    else:
        assert b"authorization: basic" in request.lower() and "client_id" not in posted
    assert (await client.post(_BASE + "/finish", headers=headers, json=body)).status_code == 409
    (item,) = (await client.get("/api/v1/channels")).json()
    assert item["shared_credentials_configured"] is (not separate)
    ru = next(d for d in item["destinations"] if d["language"] == "ru")
    assert ru["credentials_configured"] and ru["control_route_id"]
    assert "fixture-access" not in str(item)
    async with database_sessions() as session:
        row = await session.get(Credential, UUID(state))
        assert row and row.revoked_at and row.ciphertext is None
        binding = await session.scalar(select(PublicationAccountBinding))
        assert binding is not None
        account = TypeAdapter(XAccount).validate_python(
            {
                **binding.options,
                "credential_id": binding.credential_id,
            }
        )
    vault = CredentialVault.from_environment()
    await access_reference(account, vault, database_sessions)
    if separate:
        with pytest.raises(CredentialUnavailable):
            await access_reference(account, vault, database_sessions, media=True)
    assert len(wire.streams) == 2


async def test_oauth_cancel_and_stale_platform_reject_before_exchange(
    client: AsyncClient, vault_settings: None, wire: Wire
) -> None:
    platform = await _setup(client)
    headers = {"origin": _ORIGIN, **csrf(client)}
    options = {"client_id": "fixture-client", "platform_id": platform, "expected_version": 1}
    wrong_origin = await client.post(
        _BASE + "/start", headers={**headers, "origin": "https://elsewhere.test"}, json=options
    )
    assert wrong_origin.status_code == 400
    for cancel in (True, False):
        start = await client.post(_BASE + "/start", headers=headers, json=options)
        state = parse_qs(urlsplit(start.json()["authorization_url"]).query)["state"][0]
        if cancel:
            result = await client.post(_BASE + "/finish", headers=headers, json={"state": state})
            assert result.status_code == 204
        else:
            saved = await client.put(
                "/api/v1/channels/" + platform,
                headers=headers,
                json={
                    "expected_version": 1,
                    "name": "Updated",
                    "destinations": [
                        {"language": "ru", "url": "https://x.com/second"},
                        {"language": "en", "enabled": False},
                        {"language": "sr-Latn", "enabled": False},
                    ],
                },
            )
            assert saved.status_code == 200, saved.text
        result = await client.post(
            _BASE + "/finish", headers=headers, json={"state": state, "code": "code"}
        )
        assert result.status_code == 409
        assert not wire.streams


async def test_public_origin_and_expired_consent(
    client: AsyncClient,
    vault_settings: None,
    wire: Wire,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    from aelev_media_engine.jobs import utc_now

    platform = await _setup(client)
    monkeypatch.setenv("AELEV_MEDIA_PUBLIC_URL", "https://published.test/")
    catalog = (await client.get("/api/v1/channels/adapters")).json()
    (x,) = (item for item in catalog if item["key"] == "x")
    assert (
        x["browser_authorization"]["callback_path"]
        == "https://published.test" + _BASE + "/callback"
    )
    options = {"client_id": "fixture-client", "platform_id": platform, "expected_version": 1}
    headers = {"origin": "https://published.test", **csrf(client)}
    rejected = await client.post(
        _BASE + "/start", headers={**headers, "origin": _ORIGIN}, json=options
    )
    assert rejected.status_code == 400
    start = await client.post(_BASE + "/start", headers=headers, json=options)
    assert start.status_code == 200
    state = parse_qs(urlsplit(start.json()["authorization_url"]).query)["state"][0]
    async with database_sessions.begin() as session:
        row = await session.get(Credential, UUID(state))
        assert row
        row.created_at = utc_now() - timedelta(minutes=15)
        row.expires_at = utc_now() - timedelta(minutes=5)
    refused = await client.post(
        _BASE + "/finish", headers=headers, json={"state": state, "code": "fixture-code"}
    )
    assert refused.status_code == 409
    assert (await client.post(_BASE + "/start", headers=headers, json=options)).status_code == 200
    async with database_sessions() as session:
        row = await session.get(Credential, UUID(state))
        assert row and row.revoked_at and row.ciphertext is None
    assert not wire.streams
