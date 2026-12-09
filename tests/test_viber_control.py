import argparse
import json
from asyncio import gather
from base64 import b64encode
from datetime import timedelta
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_automatic_delivery_app import _TICK_SECRET, _tick
from test_editorial_api import editorial_client as editorial_client
from test_publication_targets import _platform, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.adapters.viber import channel as viber_channel
from aelev_media_engine.adapters.viber import cli
from aelev_media_engine.adapters.viber import control as viber_control
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_route_models import ControlAttempt, ControlRoute
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND
from aelev_media_engine.security.credentials import CredentialVault
from aelev_media_engine.security.egress import (
    CredentialReference,
    ExternalRequestError,
    ExternalResponse,
)
from aelev_media_engine.security.models import SecurityAudit

pytestmark = pytest.mark.postgres

_CHANNEL = "https://invite.viber.com/?g2=TestInvite%2F%2B0123"
_TOKEN = "fixture-viber-token-81abce3"
_TITLE = "Проверка выпуска"
_TEXT = "Контрольное сообщение со ссылкой https://example.org/notes."


@pytest.mark.parametrize("mode", ["shared", "separate", "legacy"])
async def test_viber_token_can_be_replaced_without_reentering_channel_name(
    mode: str,
    editorial_client: AsyncClient,
    database_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "AELEV_MEDIA_CREDENTIAL_KEYS_JSON",
        json.dumps({"test": b64encode(bytes(32)).decode()}),
    )
    monkeypatch.setenv("AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY", "test")
    new_token = "fixture-viber-replacement"

    async def account_info(token: SecretStr) -> ExternalResponse:
        data = {
            "status": 0,
            "id": "pa:9999" if token.get_secret_value() == "foreign-channel" else "pa:1001",
            "name": "Fixture Viber",
            "members": [{"id": "sender-fixture", "role": "superadmin"}],
        }
        return ExternalResponse(
            200,
            "application/json",
            {},
            json.dumps(data).encode(),
            "https://chatapi.viber.com/pa/get_account_info",
        )

    monkeypatch.setattr(viber_channel, "request_viber_channel_info", account_info)
    await create_owner(editorial_client)
    await login(editorial_client, "owner", _OWNER_PASSWORD)
    destinations: list[dict[str, object]] = [
        {"language": "ru", "url": _CHANNEL},
        {"language": "en", "enabled": False},
        {"language": "sr-Latn", "enabled": False},
    ]
    payload = {
        "name": "Viber",
        "adapter": "viber",
        "credential_mode": "separate" if mode == "legacy" else mode,
    }
    inputs = {"token": _TOKEN, "channel_name": "Fixture Viber"}
    if mode == "shared":
        created = await _register(
            editorial_client, {**payload, "destinations": destinations, "credentials": inputs}
        )
        assert created["shared_credentials_configured"]
        assert set(created["shared_credential_fields"]) == set(inputs)
    else:
        registered = (
            destinations
            if mode == "legacy"
            else [
                {**destinations[0], "credentials": inputs},
                *destinations[1:],
            ]
        )
        created = await _register(editorial_client, {**payload, "destinations": registered})

    vault = CredentialVault.from_environment()
    scope = viber_channel.viber_channel_scope("pa:1001")
    [target] = [item for item in created["destinations"] if item["enabled"]]
    old_route = target["control_route_id"]
    if mode == "legacy":
        async with database_sessions.begin() as session:
            credential_id = await vault.store(session, scope, SecretStr(_TOKEN))
            legacy_route = await propose_control_route(
                session,
                UUID(target["id"]),
                adapter_key="viber",
                credential_ref=str(credential_id),
                now=utc_now(),
            )
        old_route = str(legacy_route.id)
        [listed] = (await editorial_client.get("/api/v1/channels")).json()
        [previous] = [item for item in listed["destinations"] if item["enabled"]]
        assert previous["credentials_configured"] and previous["control_route_id"] == old_route

    path = f"/api/v1/channels/{created['id']}"
    update = {**payload, "destinations": destinations, "expected_version": created["version"]}
    if mode == "legacy":
        wrong = await editorial_client.put(
            path,
            headers=csrf(editorial_client),
            json={
                **update,
                "destinations": [
                    {**destinations[0], "credentials": {"token": "foreign-channel"}},
                    *destinations[1:],
                ],
            },
        )
        assert wrong.status_code == 422, wrong.text
    if mode == "shared":
        changes = {**update, "credentials": {"token": new_token}}
    else:
        changes = {
            **update,
            "destinations": [
                {**destinations[0], "credentials": {"token": new_token}},
                *destinations[1:],
            ],
        }
    saved = await editorial_client.put(path, headers=csrf(editorial_client), json=changes)
    assert saved.status_code == 200, saved.text
    assert new_token not in saved.text and _TOKEN not in saved.text
    [target] = [item for item in saved.json()["destinations"] if item["enabled"]]
    assert target["control_route_id"] != old_route
    assert set(target["credential_fields"]) == set(inputs)
    async with database_sessions() as session:
        route = await session.get_one(ControlRoute, UUID(target["control_route_id"]))
        old = await session.get_one(ControlRoute, UUID(old_route))
        assert await vault.resolve(session, UUID(route.credential_ref), scope) == SecretStr(
            new_token
        )
        assert await vault.resolve(session, UUID(old.credential_ref), scope) == SecretStr(_TOKEN)


@pytest.mark.parametrize(
    "result",
    ["accepted", "timeout", "permission", "wrong_channel", "stale", "revoked", "missing_receipt"],
)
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

    async def account_info(token: SecretStr) -> ExternalResponse:
        nonlocal account_checks
        account_checks += 1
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
            b'{"status":7}'
            if result == "permission"
            else b'{"status":0,"message_token":7451876841241793}',
            "https://chatapi.viber.com/pa/post",
        )

    monkeypatch.setattr(viber_channel, "request_viber_channel_info", account_info)
    monkeypatch.setattr(viber_control, "request_viber_control_post", post)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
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
        if result == "revoked":
            assert (await client.delete(status_path, headers=csrf(client))).status_code == 204
            await _tick(client)
            assert (await client.post(confirm_path, headers=csrf(client))).status_code == 409
            status = (await client.get(status_path)).json()
            assert status["attempt_state"] is None and status["revoked_at"] is not None
            assert (await client.get(route_path)).json()["qualified_at"] is None
            assert not real_posts
            return

        accepted = result in {"accepted", "stale", "missing_receipt"}
        expected = "accepted" if accepted else "unknown"
        if result in {"permission", "wrong_channel"}:
            expected = "absent"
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
        assert account_checks == 2
        expected_posts = (
            [] if result == "wrong_channel" else [("sender-fixture", f"*{_TITLE}*\n\n{_TEXT}")]
        )
        assert real_posts == expected_posts
        assert (await client.get(route_path)).json()["qualified_at"] is None
        assert (await client.post(confirm_path)).status_code == 403
        if result == "stale":
            async with database_sessions.begin() as session:
                replacement = await propose_control_route(
                    session,
                    UUID(route["destination_id"]),
                    adapter_key=route["adapter_key"],
                    credential_ref="fixture:replacement",
                    now=utc_now(),
                )
            other_path = f"/api/v1/channels/control-routes/{replacement.id}"
            mismatched = await client.post(
                f"{other_path}/approvals/{approval_id}/confirm", headers=csrf(client)
            )
            assert mismatched.status_code == 404, mismatched.text
            assert (await client.get(other_path)).json()["qualified_at"] is None
        elif result == "missing_receipt":
            async with database_sessions.begin() as session:
                await session.execute(
                    update(ControlAttempt)
                    .where(ControlAttempt.approval_id == UUID(approval_id))
                    .values(provider_reference=None)
                )

        if result == "accepted":
            first, repeated = await gather(
                client.post(confirm_path, headers=csrf(client)),
                client.post(confirm_path, headers=csrf(client)),
            )
            assert first.status_code == repeated.status_code == 200, (first.text, repeated.text)
            confirmed = first.json()
            assert confirmed == repeated.json()
            assert confirmed["id"] == approval_id and confirmed["route_id"] == route["id"]
            assert confirmed["attempt_state"] == "published"
            assert confirmed["title"] == _TITLE and confirmed["text"] == _TEXT
            qualified_at = (await client.get(route_path)).json()["qualified_at"]
            assert qualified_at is not None
            retry = await client.post(confirm_path, headers=csrf(client))
            assert retry.status_code == 200 and retry.json() == confirmed
            assert (await client.get(route_path)).json()["qualified_at"] == qualified_at
            await _tick(client)
            assert real_posts == expected_posts
        else:
            rejected = await client.post(confirm_path, headers=csrf(client))
            assert rejected.status_code == 409, rejected.text
            assert (await client.get(route_path)).json()["qualified_at"] is None
            assert (await client.get(status_path)).json()["attempt_state"] == expected

        owner_id = UUID((await client.get("/api/v1/auth/session")).json()["actor"]["actor_id"])
        async with database_sessions() as session:
            attempt = await session.scalar(
                select(ControlAttempt).where(ControlAttempt.approval_id == UUID(approval_id))
            )
            assert attempt is not None
            if accepted and result != "missing_receipt":
                assert attempt.provider_reference == f"viber:v1:{attempt.id}:7451876841241793"
            else:
                assert attempt.provider_reference is None
            audit = await session.execute(
                select(SecurityAudit.action, SecurityAudit.actor_id).where(
                    SecurityAudit.subject_id.in_((attempt.id, UUID(route["id"]))),
                    SecurityAudit.action.in_(
                        ("publication.control_confirmed_by_editor", "publication.control_qualified")
                    ),
                )
            )
            assert sorted(audit.tuples()) == (
                [
                    ("publication.control_confirmed_by_editor", owner_id),
                    ("publication.control_qualified", owner_id),
                ]
                if result == "accepted"
                else []
            )
            jobs = await session.scalar(
                select(func.count()).select_from(Job).where(Job.kind == CONTROL_DELIVERY_KIND)
            )
            assert jobs == 1
