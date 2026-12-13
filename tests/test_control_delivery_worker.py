import asyncio
import hashlib
import hmac
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, update
from test_publication_targets import Sessions, _platform, _register
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job, JobState
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_transport import (
    ControlDeliveryRequest,
    ControlObservation,
)
from aelev_media_engine.publication.control_worker import CONTROL_DELIVERY_KIND
from aelev_media_engine.publication.models import Platform

pytestmark = pytest.mark.postgres
_TICK_SECRET = "controlled-publication-fixture"
_PAUSE = "/api/v1/distribution/pause"


class ControlAdapterFixture:
    def __init__(self, expire_lease: Sessions | None = None) -> None:
        self.expire_lease = expire_lease
        self.sent: list[ControlDeliveryRequest] = []
        self.lookups: list[tuple[ControlDeliveryRequest, str | None]] = []

    def permits_target(self, request: ControlDeliveryRequest) -> bool:
        return request.destination_url == "https://editorial.test/en"

    async def publish(self, request: ControlDeliveryRequest) -> ControlObservation:
        self.sent.append(request)
        if self.expire_lease is not None:
            async with self.expire_lease.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.kind == CONTROL_DELIVERY_KIND)
                    .values(lease_expires_at=utc_now() - timedelta(seconds=1))
                )
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference="test-post-1",
        )

    async def lookup(
        self, request: ControlDeliveryRequest, provider_reference: str | None
    ) -> ControlObservation:
        self.lookups.append((request, provider_reference))
        return ControlObservation(
            attempt_id=uuid4() if len(self.lookups) == 1 else request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference="test-post-1",
        )


async def _tick(client: AsyncClient, sessions: Sessions) -> None:
    async with sessions.begin() as session:
        await session.execute(
            update(Job)
            .where(Job.kind == CONTROL_DELIVERY_KIND)
            .values(available_at=utc_now() - timedelta(seconds=1))
        )
    tick_id = str(uuid4())
    timestamp = str(int(utc_now().timestamp()))
    digest = hashlib.sha256(b"").hexdigest()
    signature = hmac.new(
        _TICK_SECRET.encode(), f"v1\n{timestamp}\n{tick_id}\n{digest}".encode(), "sha256"
    ).hexdigest()
    response = await client.post(
        "/internal/tick",
        headers={
            "X-AELEV-Tick-ID": tick_id,
            "X-AELEV-Tick-Timestamp": timestamp,
            "X-AELEV-Tick-Signature": f"sha256={signature}",
        },
    )
    assert response.status_code == 200, response.text


async def _pause(client: AsyncClient, paused: bool) -> None:
    response = await client.put(_PAUSE, headers=csrf(client), json={"paused": paused})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("lose_lease", [False, True], ids=["published-reply", "expired-lease"])
async def test_signed_tick_activates_only_after_matching_lookup_without_resending(
    database_sessions: Sessions, migrated_schema: Settings, lose_lease: bool
) -> None:
    adapter = ControlAdapterFixture(database_sessions if lose_lease else None)
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1),
        control_adapters={"fixture": adapter},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await _register(client, _platform("Контрольная площадка", "editorial"))
        target = next(item for item in platform["destinations"] if item["language"] == "en")
        async with database_sessions.begin() as session:
            proposal = await propose_control_route(
                session,
                UUID(target["id"]),
                adapter_key="fixture",
                credential_ref="fixture:editorial-en",
                now=utc_now(),
            )
        route_path = f"/api/v1/channels/control-routes/{proposal.id}"
        preview = await client.get(route_path)
        assert preview.status_code == 200, preview.text
        assert "credential_ref" not in preview.json()
        scheduled_at = utc_now() + timedelta(seconds=1)
        approval = await client.post(
            route_path + "/approvals",
            headers=csrf(client),
            json={
                "expected_route_token": preview.json()["route_token"],
                "scheduled_at": scheduled_at.isoformat(),
                "title": "Control title",
                "text": "Separate control post",
            },
        )
        assert approval.status_code == 200, approval.text
        result_path = f"{route_path}/approvals/{approval.json()['id']}"
        assert approval.json()["attempt_state"] is None
        recover_path = f"{result_path}/reconcile"
        assert (await client.post(recover_path, headers=csrf(client))).status_code == 409

        await _pause(client, True)
        await asyncio.sleep(max(0.0, (scheduled_at - utc_now()).total_seconds()))
        for _ in range(9):
            await _tick(client, database_sessions)
        assert not adapter.sent
        assert (await client.get(result_path)).json()["attempt_state"] is None
        await _pause(client, False)
        await _tick(client, database_sessions)
        assert len(adapter.sent) == 1
        sent = adapter.sent[0]
        assert sent.route_id == proposal.id and sent.text == "Separate control post"
        assert (await client.get(route_path)).json()["qualified_at"] is None
        expected = "reserved" if lose_lease else "accepted"
        assert (await client.get(result_path)).json()["attempt_state"] == expected
        confirm = await client.post(f"{result_path}/confirm", headers=csrf(client))
        assert confirm.status_code == 409, confirm.text
        assert (await client.get(route_path)).json()["qualified_at"] is None

        await _pause(client, True)
        await _tick(client, database_sessions)
        assert (await client.get(route_path)).json()["qualified_at"] is None
        assert len(adapter.lookups) == 1
        assert adapter.lookups[0] == (sent, None if lose_lease else "test-post-1")
        if lose_lease:
            async with database_sessions.begin() as session:
                await session.execute(
                    update(Job)
                    .where(Job.kind == CONTROL_DELIVERY_KIND)
                    .values(state=JobState.DEAD_LETTER)
                )
            assert (await client.get(result_path)).json()["job_state"] == "dead_letter"
            async with database_sessions.begin() as locked:
                await locked.scalar(
                    select(Platform).where(Platform.id == UUID(platform["id"])).with_for_update()
                )
                resumed = await asyncio.wait_for(
                    asyncio.gather(
                        client.post(recover_path, headers=csrf(client)),
                        client.post(recover_path, headers=csrf(client)),
                    ),
                    timeout=3,
                )
            assert all(response.status_code == 202 for response in resumed)
            assert all(response.json()["job_state"] == "queued" for response in resumed)
            async with database_sessions() as session:
                assert (
                    await session.scalar(
                        select(func.count())
                        .select_from(Job)
                        .where(Job.kind == CONTROL_DELIVERY_KIND)
                    )
                    == 2
                )
        await _tick(client, database_sessions)
        assert (await client.get(result_path)).json()["attempt_state"] == "published"
        qualified_at = (await client.get(route_path)).json()["qualified_at"]
        assert qualified_at is not None
        assert len(adapter.sent) == 1 and len(adapter.lookups) == 2

        await _pause(client, False)
        assert (await client.post(recover_path, headers=csrf(client))).status_code == 409
        await _tick(client, database_sessions)
        panel = (await client.get(f"{route_path}/panel")).json()
        assert panel["route"]["current"] and panel["route"]["qualified_at"] == qualified_at
        assert panel["approval"]["attempt_state"] == "published"
        assert len(adapter.sent) == 1 and len(adapter.lookups) == 2
