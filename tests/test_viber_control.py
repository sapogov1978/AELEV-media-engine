import argparse
import json
from asyncio import gather
from base64 import b64encode
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_publication_targets import _platform, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine import __main__ as cli
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import viber_control, viber_webhook
from aelev_media_engine.publication.control_route_models import ControlAttempt
from aelev_media_engine.publication.control_routes import record_control_observation
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
    ViberSetupMethod,
)
from aelev_media_engine.security.models import SecurityAudit

pytestmark = pytest.mark.postgres

_CHANNEL = "https://invite.viber.com/?g2=TestInvite%2F%2B0123"
_TOKEN = "fixture-viber-token-81abce3"
_TITLE = "Проверка выпуска"
_TEXT = "Контрольное сообщение со ссылкой https://example.org/notes."


@pytest.mark.parametrize("result", ["accepted", "timeout", "wrong_channel"])
async def test_viber_control_respects_approval_and_never_repeats_send(
    result: str,
    migrated_schema: Settings,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = b"c" * 32
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON", json.dumps({"test": b64encode(key).decode()})
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    monkeypatch.setenv("AELEV_MEDIA_VIBER_CHANNEL_TOKEN", _TOKEN)
    tick = InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1)
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=tick,
    )
    account_checks = 0
    real_posts: list[tuple[str, str]] = []

    async def account_info(
        method: ViberSetupMethod, token: SecretStr, *, callback_url: str | None = None
    ) -> ExternalResponse:
        nonlocal account_checks
        account_checks += 1
        assert method == "get_account_info" and callback_url is None
        assert token.get_secret_value() == _TOKEN
        channel_id = "pa:1002" if result == "wrong_channel" and account_checks > 1 else "pa:1001"
        payload = {
            "status": 0,
            "id": channel_id,
            "name": "Fixture Viber",
            "members": [{"id": "sender-fixture", "role": "superadmin"}],
        }
        return ExternalResponse(
            200,
            "application/json",
            {},
            json.dumps(payload).encode(),
            "https://chatapi.viber.com/pa/get_account_info",
        )

    async def post(
        reference: CredentialReference, *, sender_id: str, text: str, **_options: object
    ) -> ExternalResponse:
        assert reference.origin == "https://chatapi.viber.com" and reference.revision is not None
        real_posts.append((sender_id, text))
        if result == "timeout":
            raise ExternalRequestError("timeout")
        return ExternalResponse(
            200,
            "application/json",
            {},
            b'{"status":0,"message_token":7451876841241793}',
            "https://chatapi.viber.com/pa/post",
        )

    monkeypatch.setattr(viber_webhook, "request_viber_setup", account_info)
    monkeypatch.setattr(viber_control, "request_viber_control_post", post)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        owner_id = UUID(await create_owner(client))
        await login(client, "owner", _OWNER_PASSWORD)
        platform = _platform("Вайбер тест", "viber-test")
        for destination in platform["destinations"]:
            if destination["language"] == "ru":
                destination["url"] = _CHANNEL
            else:
                destination["enabled"] = False
                del destination["url"]
        await _register(client, platform)
        await cli._prepare_viber_control(
            argparse.Namespace(channel_url=_CHANNEL, channel_name="Fixture Viber", editor="owner"),
            database_sessions,
        )
    output = capsys.readouterr().out
    assert _TOKEN not in output
    prepared = json.loads(output)
    monkeypatch.setenv("AELEV_MEDIA_VIBER_CHANNELS_JSON", json.dumps([prepared["account"]]))

    app = create_app(migrated_schema, inbound_settings=tick)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await login(client, "owner", _OWNER_PASSWORD)
        route_path = f"/api/v1/channels/control-routes/{prepared['route_id']}"
        route = (await client.get(route_path)).json()
        assert route["destination_url"] == _CHANNEL and route["qualified_at"] is None
        await _tick(client)
        assert real_posts == [] and account_checks == 1

        approval = {
            "title": _TITLE,
            "text": _TEXT,
            "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            "expected_route_token": route["route_token"],
        }
        invalid = await client.post(
            route_path + "/approvals", headers=csrf(client), json={**approval, "text": "x" * 7000}
        )
        assert invalid.status_code == 422
        response = await client.post(route_path + "/approvals", headers=csrf(client), json=approval)
        assert response.status_code == 200, response.text
        approval_id = response.json()["id"]
        status_path = f"{route_path}/approvals/{approval_id}"
        confirm_path = f"{status_path}/confirm"
        assert (await client.post(confirm_path, headers=csrf(client))).status_code == 409
        expected = "accepted" if result == "accepted" else "unknown"
        for _ in range(3):
            async with database_sessions.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.kind == CONTROL_DELIVERY_KIND)
                    .values(available_at=utc_now() - timedelta(seconds=1))
                )
            await _tick(client)
            status = await client.get(status_path)
            assert status.json()["attempt_state"] == expected
            assert status.json()["job_state"] == "succeeded"
        assert account_checks == 2
        assert real_posts == (
            [] if result == "wrong_channel" else [("sender-fixture", f"*{_TITLE}*\n\n{_TEXT}")]
        )
        assert (await client.get(route_path)).json()["qualified_at"] is None
        assert (
            await client.post(f"{status_path}/reconcile", headers=csrf(client))
        ).status_code == 409
        assert (await client.post(confirm_path)).status_code == 403
        missing = await client.post(
            f"{route_path}/approvals/{uuid4()}/confirm", headers=csrf(client)
        )
        assert missing.status_code == 404
        if result == "accepted":
            first, repeated = await gather(
                client.post(confirm_path, headers=csrf(client)),
                client.post(confirm_path, headers=csrf(client)),
            )
            assert first.status_code == repeated.status_code == 200
            assert first.json() == repeated.json()
            assert first.json()["attempt_state"] == "published"
            assert first.json()["title"] == _TITLE and first.json()["text"] == _TEXT
            assert (await client.get(route_path)).json()["qualified_at"] is not None
        else:
            assert (await client.post(confirm_path, headers=csrf(client))).status_code == 409
            assert (await client.get(route_path)).json()["qualified_at"] is None

        async with database_sessions.begin() as session:
            attempt = await session.scalar(
                select(ControlAttempt).where(ControlAttempt.approval_id == UUID(approval_id))
            )
            assert attempt is not None
            if result == "accepted":
                assert attempt.provider_reference == f"viber:v1:{attempt.id}:7451876841241793"
                saved = await record_control_observation(
                    session,
                    UUID(approval_id),
                    ControlObservation(
                        state="accepted",
                        attempt_id=attempt.id,
                        destination_url=_CHANNEL,
                        provider_reference=attempt.provider_reference,
                    ),
                    now=utc_now(),
                )
                assert saved.state == "published"
                audits = (
                    await session.scalars(
                        select(SecurityAudit).where(
                            SecurityAudit.action.in_(
                                (
                                    "publication.control_confirmed_by_editor",
                                    "publication.control_qualified",
                                )
                            )
                        )
                    )
                ).all()
                assert len(audits) == 2
                assert {(item.action, item.actor_id) for item in audits} == {
                    ("publication.control_confirmed_by_editor", owner_id),
                    ("publication.control_qualified", owner_id),
                }
            else:
                assert attempt.provider_reference is None
