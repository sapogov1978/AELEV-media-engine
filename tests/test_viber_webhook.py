import argparse
import hmac
import json
from base64 import b64encode
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_security_api import _BOOTSTRAP_TOKEN, create_owner

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound_adapters.viber import cli
from aelev_media_engine.inbound_models import InboundEvent
from aelev_media_engine.provider_clients.viber import channel as viber_channel
from aelev_media_engine.provider_clients.viber.transport import ViberSetupMethod
from aelev_media_engine.security.access import AuthorizationError
from aelev_media_engine.security.credentials import CredentialScope, CredentialVault
from aelev_media_engine.security.egress import ExternalResponse
from aelev_media_engine.security.models import Credential

pytestmark = pytest.mark.postgres

_TOKEN = "fixture-viber-token-81abce2"
_ORIGIN = "https://editorial.test"
_BODY = b'{"event":"webhook","timestamp":1457764197627,"message_token":241256543215}'
_SIGNATURE_HEADER = "X-Viber-Content-Signature"


def _signature(body: bytes, token: str = _TOKEN) -> str:
    return hmac.digest(token.encode(), body, "sha256").hex()


async def test_viber_registration_reuses_credential_and_checks_signed_callback(
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = b"v" * 32
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON", json.dumps({"test": b64encode(key).decode()})
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    monkeypatch.setenv("AELEV_MEDIA_VIBER_CHANNEL_TOKEN", _TOKEN)
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    )
    callbacks: list[str] = []
    methods: list[str] = []

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as client,
    ):
        await create_owner(client)

        async def fake_viber_setup(
            method: ViberSetupMethod, token: SecretStr, *, callback_url: str | None = None
        ) -> ExternalResponse:
            methods.append(method)
            assert token.get_secret_value() == _TOKEN
            if method == "get_account_info":
                assert callback_url is None
                payload: dict[str, object] = {
                    "status": 0,
                    "Id": "pa:54321",
                    "name": "Fixture channel",
                    "members": [{"id": "test-id", "role": "superadmin"}],
                }
            else:
                assert callback_url is not None and callback_url.startswith(
                    f"{_ORIGIN}/webhooks/viber/"
                )
                callbacks.append(callback_url)
                callback = await client.post(
                    callback_url,
                    content=_BODY,
                    headers={_SIGNATURE_HEADER: _signature(_BODY)},
                )
                assert callback.status_code == 200, callback.text
                payload = {"status": 1 if len(callbacks) == 1 else 0}
            return ExternalResponse(
                200,
                "application/json",
                {},
                json.dumps(payload).encode(),
                f"https://chatapi.viber.com/pa/{method}",
            )

        monkeypatch.setattr(viber_channel, "request_viber_setup", fake_viber_setup)
        with pytest.raises(AuthorizationError):
            await cli._connect_viber_webhook(
                argparse.Namespace(
                    editor="missing", origin=_ORIGIN, channel_name="Fixture channel"
                ),
                database_sessions,
            )
        assert methods == []
        with pytest.raises(ValueError, match="отличается"):
            await cli._connect_viber_webhook(
                argparse.Namespace(editor="owner", origin=_ORIGIN, channel_name="Other channel"),
                database_sessions,
            )
        assert methods == ["get_account_info"] and callbacks == []

        args = argparse.Namespace(editor="owner", origin=_ORIGIN, channel_name="Fixture channel")
        with pytest.raises(ValueError, match="Код 1"):
            await cli._connect_viber_webhook(args, database_sessions)
        await cli._connect_viber_webhook(args, database_sessions)
        output = capsys.readouterr()
        assert _TOKEN not in output.out + output.err
        result = json.loads(output.out)
        credential_id = UUID(result["credential_id"])
        assert result["webhook"] == "registered"
        callback_path = f"/webhooks/viber/{credential_id}"
        assert callbacks == [f"{_ORIGIN}{callback_path}"] * 2
        assert methods == [
            "get_account_info",
            "get_account_info",
            "set_webhook",
            "get_account_info",
            "set_webhook",
        ]

        assert (await client.post(callback_path, content=_BODY)).status_code == 401
        invalid_signature = await client.post(
            callback_path,
            content=_BODY + b" ",
            headers={_SIGNATURE_HEADER: _signature(_BODY)},
        )
        assert invalid_signature.status_code == 401
        duplicate_signature = await client.post(
            callback_path,
            content=_BODY,
            headers=[(_SIGNATURE_HEADER, _signature(_BODY))] * 2,
        )
        assert duplicate_signature.status_code == 401
        invalid_body = b'{"event":true}'
        assert (
            await client.post(
                callback_path,
                content=invalid_body,
                headers={_SIGNATURE_HEADER: _signature(invalid_body)},
            )
        ).status_code == 400
        signed = {_SIGNATURE_HEADER: _signature(_BODY)}
        assert (await client.post(callback_path, content=_BODY, headers=signed)).status_code == 200

        vault = CredentialVault.from_environment()
        async with database_sessions.begin() as session:
            credentials = (await session.scalars(select(Credential))).all()
            assert len(credentials) == 1 and credentials[0].id == credential_id
            credential = credentials[0]
            assert (
                credential.ciphertext is not None and _TOKEN.encode() not in credential.ciphertext
            )
            assert await session.scalar(select(InboundEvent.id)) is None
            scope = CredentialScope(credential.provider, credential.account, credential.operation)
            await vault.revoke(session, credential_id, scope)

        assert (await client.post(callback_path, content=_BODY, headers=signed)).status_code == 401
        wrong_path = f"/webhooks/viber/{uuid4()}"
        assert (await client.post(wrong_path, content=_BODY, headers=signed)).status_code == 401
