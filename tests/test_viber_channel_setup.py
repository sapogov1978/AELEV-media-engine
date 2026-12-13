import json
from base64 import b64encode
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_api import editorial_client as editorial_client
from test_external_egress import Wire, response
from test_external_egress import wire as wire
from test_publication_targets import _register
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.publication.control_route_models import ControlRoute

pytestmark = pytest.mark.postgres

_TOKEN = "fixture-channel-token-8df"
_ORIGIN = "https://public.example.org"
_TEXT = "Проверка канала"
_ACCOUNT = {
    "status": 0,
    "id": "pa:1001",
    "name": "Fixture Viber",
    "members": [{"id": "sender-fixture", "role": "superadmin"}],
}
_MISSING = {"status": 10, "status_message": "webhookNotSet"}
_OK = {"status": 0}
_SENT = {"status": 0, "message_token": 12345}


@pytest.mark.parametrize(
    ("origin", "answers", "paths", "state", "rejection"),
    [
        (None, [_MISSING, _OK, _SENT], "post set_webhook post", "accepted", None),
        (_ORIGIN + "/", [_MISSING, _OK, _SENT], "post set_webhook post", "accepted", None),
        (_ORIGIN, [_SENT], "post", "accepted", None),
        (_ORIGIN, [{"status": 8}], "post", "absent", "account_not_found"),
        (_ORIGIN, [_MISSING, {"status": 1}], "post set_webhook", "absent", "webhook_not_set"),
        (_ORIGIN, [_MISSING, {"status": False}], "post set_webhook", "absent", "webhook_not_set"),
        (_ORIGIN, [_MISSING, _OK, _MISSING], "post set_webhook post", "absent", "webhook_not_set"),
        (_ORIGIN, [_MISSING, _OK, {}], "post set_webhook post", "unknown", None),
        (_ORIGIN, [{**_MISSING, "message_token": 42}], "post", "unknown", None),
        ("", [_MISSING], "post", "absent", "webhook_not_set"),
        ("http://example.org", [_MISSING], "post", "absent", "webhook_not_set"),
        (_ORIGIN + "/path", [_MISSING], "post", "absent", "webhook_not_set"),
        (_ORIGIN + "?test=1", [_MISSING], "post", "absent", "webhook_not_set"),
    ],
)
async def test_viber_connects_only_a_missing_webhook_for_the_approved_channel(
    origin: str | None,
    answers: list[dict[str, object]],
    paths: str,
    state: str,
    rejection: str | None,
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    wire: Wire,
) -> None:
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON", json.dumps({"test": b64encode(bytes(32)).decode()})
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    if origin == "":
        monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    else:
        monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://render.example.org")
    if origin is None:
        monkeypatch.delenv("AELEV_MEDIA_PUBLIC_URL", raising=False)
    else:
        monkeypatch.setenv("AELEV_MEDIA_PUBLIC_URL", origin)
    wire.responses.extend(
        response(200, json.dumps(item).encode(), b"Content-Type: application/json")
        for item in [_ACCOUNT, _ACCOUNT, *answers]
    )
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(
        client,
        {
            "name": "Viber",
            "adapter": "viber",
            "credential_mode": "separate",
            "destinations": [
                {
                    "language": "ru",
                    "url": "https://invite.viber.com/?g2=TestInvite%2F%2B0123",
                    "credentials": {"token": _TOKEN, "channel_name": _ACCOUNT["name"]},
                },
                {"language": "en", "enabled": False},
                {"language": "sr-Latn", "enabled": False},
            ],
        },
    )
    [target] = [item for item in platform["destinations"] if item["enabled"]]
    route_id = target["control_route_id"]
    path = f"/api/v1/channels/control-routes/{route_id}"
    route = (await client.get(path)).json()
    assert len(wire.streams) == 1
    approved = await client.post(
        path + "/approvals",
        headers=csrf(client),
        json={"text": _TEXT, "expected_route_token": route["route_token"]},
    )
    assert approved.status_code == 200, approved.text
    panel = (await client.get(path + "/panel")).json()
    approval = panel["approval"]
    assert approval["attempt_state"] == state
    assert panel["route"]["qualified_at"] is None
    if rejection == "webhook_not_set":
        assert "webhook" in approval["rejection_message"]
    if rejection == "account_not_found":
        assert "не нашла аккаунт" in approval["rejection_message"]
    if rejection is None:
        assert approval["rejection_message"] is None
    assert _TOKEN not in json.dumps(panel)
    async with database_sessions() as session:
        credential_id = (await session.get_one(ControlRoute, UUID(route_id))).credential_ref
    methods = ["get_account_info", "get_account_info", *paths.split()]
    for stream, method in zip(wire.streams, methods, strict=True):
        headers, body = bytes(stream.request).split(b"\r\n\r\n", 1)
        assert stream.tls_hostname == "chatapi.viber.com"
        assert headers.startswith(f"POST /pa/{method} ".encode())
        assert _TOKEN.encode() not in headers
        fields = {"auth_token": _TOKEN}
        if method == "post":
            fields.update({"from": "sender-fixture", "type": "text", "text": _TEXT})
        elif method == "set_webhook":
            base = _ORIGIN if origin else "https://render.example.org"
            fields["url"] = f"{base}/webhooks/viber/{credential_id}"
        assert json.loads(body) == fields
