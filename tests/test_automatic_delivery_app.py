import asyncio
import hashlib
import hmac
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from conftest import editor_principal, run_cli
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, update
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _legacy_manual_approval,
    _new_draft,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_publication_targets import (
    editorial_client as editorial_client,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine import jobs
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.inbound import InboundSettings
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_route_schemas import ControlApprovalInput
from aelev_media_engine.publication.control_routes import (
    approve_control_route,
    propose_control_route,
    record_control_observation,
    reserve_control_attempt,
)
from aelev_media_engine.publication.control_transport import ControlObservation

pytestmark = pytest.mark.postgres
_TICK_SECRET = "automatic-publication-fixture"


class AutomaticPublisherFixture:
    def __init__(self) -> None:
        self.sent: list[AutomaticDeliveryRequest] = []
        self.checked: list[AutomaticDeliveryRequest] = []

    def permits_target(self, request: AutomaticDeliveryRequest) -> bool:
        return (
            request.destination_url == "https://editorial.test/en"
            and request.credential_ref == "fixture:auto-en"
        )

    def supports_content(self, request: AutomaticDeliveryRequest) -> bool:
        return request.image is not None and request.image.media_type == "image/jpeg"

    async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
        self.sent.append(request)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="accepted",
            provider_reference="ordinary-post-8",
        )

    async def lookup(
        self, request: AutomaticDeliveryRequest, provider_reference: str | None
    ) -> ControlObservation:
        assert provider_reference == "ordinary-post-8"
        self.checked.append(request)
        return ControlObservation(
            attempt_id=request.attempt_id,
            destination_url=request.destination_url,
            state="published",
            provider_reference=provider_reference,
        )


async def _tick(client: AsyncClient) -> None:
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


async def test_qualified_ordinary_publication_is_scheduled_reconciled_and_cancellable(
    database_sessions: Sessions, migrated_schema: Settings
) -> None:
    publisher = AutomaticPublisherFixture()
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=1),
        control_adapters={},
        automatic_adapters={
            "fixture": publisher,
            PUBLICATION_FIXTURE_KEY: PublicationFixturePublisher(),
        },
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        editor = await editor_principal(client, database_sessions)
        platform = await _register(client, _platform("Площадка редакции", "editorial"))
        destination = next(
            item["id"] for item in platform["destinations"] if item["language"] == "en"
        )
        async with database_sessions.begin() as session:
            route = await propose_control_route(
                session,
                UUID(destination),
                adapter_key="fixture",
                credential_ref="fixture:auto-en",
                now=utc_now(),
            )
            control = await approve_control_route(
                session,
                editor,
                route.id,
                ControlApprovalInput(
                    expected_route_token=route.route_token,
                    scheduled_at=utc_now() - timedelta(seconds=1),
                    text="Отдельная проверка маршрута",
                ),
            )
        async with database_sessions.begin() as session:
            reserved = await reserve_control_attempt(session, control.id, now=utc_now())
        async with database_sessions.begin() as session:
            await record_control_observation(
                session,
                control.id,
                ControlObservation(
                    attempt_id=reserved.request.attempt_id,
                    destination_url=reserved.request.destination_url,
                    state="published",
                    provider_reference="control-fixture",
                ),
                now=utc_now(),
            )

        async def prepare(label: str, schedule_offset: timedelta) -> tuple[str, str]:
            draft_id = await _new_draft(client, f"Текст для автоматической отправки {label}.")
            await _approve_texts(client, database_sessions, draft_id)
            path = f"/api/v1/approvals/{draft_id}"
            preview = (await client.get(path)).json()
            options = preview["available_automatic_routes"]
            assert any(
                option["destination_id"] == destination and option["route_id"] == str(route.id)
                for option in options
            )
            chosen = await client.put(
                path + "/destinations",
                headers=csrf(client),
                json={
                    "expected_version": 0,
                    "platform_names": [platform["name"]],
                    "automatic_routes": {destination: str(route.id)},
                },
            )
            assert chosen.status_code == 200, chosen.text
            approval = await _confirm(client, draft_id, chosen.json()["preview_token"])
            schedule = await client.put(
                f"/api/v1/distribution/{draft_id}/schedule",
                headers=csrf(client),
                json={
                    "approval_id": approval["id"],
                    "scheduled_at": (utc_now() + schedule_offset).isoformat(),
                },
            )
            assert schedule.status_code == 200, schedule.text
            assert schedule.json()["destinations"] == []
            [target] = schedule.json()["automatic_targets"]
            assert target["destination_id"] == destination
            return draft_id, approval["id"]

        draft_id, approval_id = await prepare("first", -timedelta(minutes=1))
        waiting_id, waiting_approval = await prepare("waiting", timedelta(hours=1))

        schedules = await client.get(
            "/api/v1/distribution/schedules",
            params={"kind": "own", "limit": 1, "include_total": True},
        )
        assert schedules.status_code == 200, schedules.text
        assert schedules.headers["X-Total-Count"] == "2"
        assert schedules.json()[0]["draft_id"] == waiting_id
        waiting_path = f"/api/v1/distribution/{waiting_id}/schedule"
        original = (await client.get(waiting_path)).json()
        move = {
            "approval_id": waiting_approval,
            "expected_scheduled_at": original["scheduled_at"],
            "scheduled_at": (utc_now() + timedelta(hours=2)).isoformat(),
        }
        assert (await client.put(waiting_path, headers=csrf(client), json=move)).status_code == 200
        stale = await client.put(waiting_path, headers=csrf(client), json=move)
        assert stale.status_code == 409

        async def plan_blocker(reader: AsyncClient) -> str | None:
            response = await reader.get(
                "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
            )
            assert response.status_code == 200, response.text
            [planned] = [
                entry
                for day in response.json()["days"]
                for entry in day["entries"]
                if entry["draft_id"] == waiting_id
            ]
            blocker = planned["blocker"]
            assert blocker is None or isinstance(blocker, str)
            return blocker

        assert await plan_blocker(client) is None
        unconfigured = create_app(migrated_schema, control_adapters={}, automatic_adapters={})
        async with (
            unconfigured.router.lifespan_context(unconfigured),
            AsyncClient(
                transport=ASGITransport(app=unconfigured), base_url=str(client.base_url)
            ) as observer,
        ):
            await login(observer, "owner", _OWNER_PASSWORD)
            offline_preview = await observer.get(f"/api/v1/approvals/{waiting_id}")
            assert offline_preview.status_code == 200
            assert offline_preview.json()["blocker"] == "automatic_route_unavailable"
            assert (await observer.get("/api/v1/content/media-plan/platforms")).json() == []
            offline_plan = await observer.get(
                "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
            )
            assert offline_plan.status_code == 404
        assert await plan_blocker(client) is None
        assert publisher.sent == []

        waiting = f"/api/v1/distribution/{waiting_id}"
        group = {
            "approval_id": waiting_approval,
            "destination_ids": [destination, "ffffffff-ffff-ffff-ffff-ffffffffffff"],
        }
        rejected = await client.post(waiting + "/cancel-pending", headers=csrf(client), json=group)
        assert rejected.status_code == 409, rejected.text
        assert (await client.get(waiting + "/automatic")).json() == []
        group["destination_ids"] = [destination]
        assert (
            await client.post(waiting + "/cancel-pending", headers=csrf(client), json=group)
        ).status_code == 204
        cancelled = await client.delete(
            f"{waiting}/destinations/{destination}/automatic", headers=csrf(client)
        )
        assert cancelled.status_code == 204, cancelled.text
        rescheduled = await client.put(
            f"{waiting}/schedule",
            headers=csrf(client),
            json={
                "approval_id": waiting_approval,
                "scheduled_at": (utc_now() - timedelta(seconds=1)).isoformat(),
            },
        )
        assert rescheduled.status_code == 200, rescheduled.text
        await _tick(client)
        assert len(publisher.sent) == 1 and publisher.sent[0].destination_id == UUID(destination)
        result_path = f"/api/v1/distribution/{draft_id}/automatic"
        started = (await client.get(result_path)).json()
        assert len(started) == 1 and started[0]["attempt_state"] == "accepted"
        sent_id = started[0]["attempt_id"]

        async def recorded_automatic_state() -> str:
            plan = (
                await client.get(
                    "/api/v1/content/media-plan", params={"platform_id": platform["id"]}
                )
            ).json()
            return str(
                next(
                    target["state"]
                    for day in plan["days"]
                    for entry in day["entries"]
                    if entry["draft_id"] == draft_id
                    for target in entry["destinations"]
                    if target["attempt_id"] == sent_id
                )
            )

        assert await recorded_automatic_state() == "accepted"
        move_started = {
            "approval_id": approval_id,
            "scheduled_at": (utc_now() + timedelta(hours=2)).isoformat(),
        }
        schedule_path = f"/api/v1/distribution/{draft_id}/schedule"
        response = await client.put(schedule_path, headers=csrf(client), json=move_started)
        assert response.status_code == 409 and "сверки" in response.json()["detail"]
        async with database_sessions.begin() as session:
            await session.execute(
                update(Job)
                .where(Job.kind == AUTOMATIC_DELIVERY_KIND)
                .values(available_at=utc_now() - timedelta(seconds=1))
            )
        await _tick(client)
        await _tick(client)
        published = (await client.get(result_path)).json()
        assert len(published) == 1 and published[0]["attempt_state"] == "published"
        assert published[0]["attempt_id"] == sent_id
        assert await recorded_automatic_state() == "published"
        assert len(publisher.checked) == 1 and len(publisher.sent) == 1
        response = await client.put(schedule_path, headers=csrf(client), json=move_started)
        assert response.status_code == 409 and "уже начался" in response.json()["detail"]
        not_dispatched = (await client.get(f"{waiting}/automatic")).json()
        assert len(not_dispatched) == 1 and not_dispatched[0]["cancelled_at"] is not None
        assert not_dispatched[0]["attempt_id"] is None

        await _tick(client)
        with pytest.raises(AssertionError, match="Откат удалит сохранённую историю публикаций"):
            run_cli(migrated_schema, "alembic", "downgrade", "0027_automatic_delivery")
        assert (await client.get(result_path)).json() == published

        alternate = await _register(client, _platform("Другая площадка редакции", "alternate"))
        await _qualify_fixture_routes(database_sessions, alternate)
        preview = await _choose(client, draft_id, 1, [alternate["name"]])
        next_approval = await _confirm(client, draft_id, preview["preview_token"])
        for delay in (1, 2):
            response = await client.put(
                schedule_path,
                headers=csrf(client),
                json={
                    "approval_id": next_approval["id"],
                    "scheduled_at": (utc_now() + timedelta(hours=delay)).isoformat(),
                },
            )
            assert response.status_code == 200, response.text

        moved_id, moved_approval = await prepare("moved", -timedelta(minutes=1))
        pause_path = "/api/v1/distribution/pause"
        response = await client.put(pause_path, headers=csrf(client), json={"paused": True})
        assert response.status_code == 200, response.text
        await _tick(client)
        moved = f"/api/v1/distribution/{moved_id}"
        pending = (await client.get(f"{moved}/automatic")).json()
        assert len(pending) == 1 and pending[0]["attempt_id"] is None
        assert pending[0]["job_state"] == "queued"
        paused_until = utc_now() + timedelta(minutes=5)
        async with database_sessions.begin() as session:
            job = await session.scalar(
                select(Job).where(
                    Job.kind == AUTOMATIC_DELIVERY_KIND,
                    Job.idempotency_key == pending[0]["intent_id"],
                )
            )
            assert job is not None
            job_id, paused_attempts = job.id, job.attempts
            job.available_at = paused_until
        await _tick(client)
        async with database_sessions() as session:
            job = await session.get_one(Job, job_id)
            assert job.attempts == paused_attempts and job.available_at == paused_until

        response = await client.put(pause_path, headers=csrf(client), json={"paused": False})
        assert response.status_code == 200, response.text
        delayed_at = utc_now() + timedelta(hours=2)
        moved_schedule = {"approval_id": moved_approval, "scheduled_at": delayed_at.isoformat()}
        response = await client.put(f"{moved}/schedule", headers=csrf(client), json=moved_schedule)
        assert response.status_code == 200, response.text
        async with database_sessions.begin() as session:
            job = await session.get_one(Job, job_id)
            job.available_at = utc_now() - timedelta(seconds=1)
        await _tick(client)
        async with database_sessions() as session:
            job = await session.get_one(Job, job_id)
            assert job.available_at == delayed_at

        moved_schedule["scheduled_at"] = pending[0]["scheduled_at"]
        response = await client.put(f"{moved}/schedule", headers=csrf(client), json=moved_schedule)
        assert response.status_code == 200, response.text
        await asyncio.gather(_tick(client), _tick(client))
        assert len(publisher.sent) == 2 and publisher.sent[-1].destination_id == UUID(destination)
        moved_status = (await client.get(f"{moved}/automatic")).json()
        assert moved_status[0]["intent_id"] == pending[0]["intent_id"]
        assert moved_status[0]["attempt_state"] == "accepted"


async def test_automatic_selection_migration_preserves_existing_manual_approval(
    editorial_client: AsyncClient, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Ручная площадка", "manual"))
    draft_id = await _new_draft(client, "Ручная публикация до появления автоматических маршрутов.")
    await _approve_texts(client, database_sessions, draft_id)
    preview = await _choose(client, draft_id, 0, [platform["name"]])
    approved = await _legacy_manual_approval(client, database_sessions, preview)

    run_cli(migrated_schema, "alembic", "downgrade", "0026_manual_release_retry")
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    restored = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    assert restored["preview_token"] == preview["preview_token"]
    assert restored["approval"]["id"] == str(approved.id)
    assert restored["approval"]["targets"] == approved.targets
    assert not restored["approval"]["current"]
    assert not restored["available_automatic_routes"]


async def test_retry_resumes_only_rejected_languages_of_selected_platform(
    database_sessions: Sessions, migrated_schema: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    recovered = False
    sends: Counter[str] = Counter()
    requests: dict[str, list[AutomaticDeliveryRequest]] = {}

    class Publisher(PublicationFixturePublisher):
        def permits_target(self, request: AutomaticDeliveryRequest) -> bool:
            return super().permits_target(request) or request.credential_ref == (
                f"renewed:{request.destination_id}"
            )

        async def publish(self, request: AutomaticDeliveryRequest) -> ControlObservation:
            sends[request.destination_url] += 1
            requests.setdefault(request.destination_url, []).append(request)
            if request.destination_url == "https://second.test/ru":
                return ControlObservation(
                    attempt_id=request.attempt_id,
                    destination_url=request.destination_url,
                    state="absent",
                    rejection="rate_limited",
                    retry_at=utc_now() + timedelta(hours=2),
                )
            if request.destination_url == "https://second.test/en":
                raise TimeoutError
            if request.language != "ru" and not recovered:
                return ControlObservation(
                    attempt_id=request.attempt_id,
                    destination_url=request.destination_url,
                    state="absent",
                    rejection="payment_required" if request.language == "en" else "permission",
                )
            return await super().publish(request)

        async def lookup(
            self, request: AutomaticDeliveryRequest, provider_reference: str | None
        ) -> ControlObservation:
            if request.destination_url == "https://second.test/en":
                return ControlObservation(
                    attempt_id=request.attempt_id,
                    destination_url=request.destination_url,
                    state="absent",
                    rejection="permission",
                )
            return await super().lookup(request, provider_reference)

    monkeypatch.setattr(automatic_worker, "_RECONCILE_DELAY", timedelta(0))
    monkeypatch.setattr(jobs, "retry_delay", lambda _: timedelta(0))
    app = create_app(
        migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)}),
        inbound_settings=InboundSettings(tick_secret=SecretStr(_TICK_SECRET), tick_max_jobs=20),
        automatic_adapters={PUBLICATION_FIXTURE_KEY: Publisher()},
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://editorial.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platforms = []
        for slug in ("first", "second"):
            platform = await _register(client, _platform(slug, slug))
            await _qualify_fixture_routes(database_sessions, platform)
            platforms.append(platform)
        draft = await _new_draft(client, "Один пост для двух площадок.")
        await _approve_texts(client, database_sessions, draft)
        preview = await _choose(client, draft, 0, ["first", "second"])
        approval = await _confirm(client, draft, preview["preview_token"])
        path = f"/api/v1/distribution/{draft}"
        result = await client.put(
            path + "/schedule",
            headers=csrf(client),
            json={"approval_id": approval["id"], "scheduled_at": utc_now().isoformat()},
        )
        assert result.status_code == 200, result.text
        for _ in range(3):
            await _tick(client)

        async def states() -> dict[str, tuple[str, str | None]]:
            records = (await client.get(path + "/automatic")).json()
            return {r["destination_url"]: (r["attempt_state"], r["rejection"]) for r in records}

        before = await states()
        paid = ("absent", "payment_required")
        forbidden = ("absent", "permission")
        assert before == {
            "https://first.test/ru": ("published", None),
            "https://first.test/en": paid,
            "https://first.test/sr-Latn": forbidden,
            "https://second.test/ru": ("absent", "rate_limited"),
            "https://second.test/en": ("unknown", None),
            "https://second.test/sr-Latn": forbidden,
        }
        plan = (
            await client.get(
                "/api/v1/content/media-plan", params={"platform_id": platforms[0]["id"]}
            )
        ).json()
        assert plan["waiting_for_retry"] == 2
        targets = [
            t
            for day in plan["days"]
            for e in day["entries"]
            if e["draft_id"] == draft
            for t in e["destinations"]
        ]
        assert {t["language"] for t in targets if t["rejection"]} == {
            "en",
            "sr-Latn",
        }
        counts = sends.copy()
        recovered = True
        async with database_sessions.begin() as session:
            for url in ("https://first.test/en", "https://first.test/ru", "https://second.test/en"):
                first_request = requests[url][0]
                replacement = await propose_control_route(
                    session,
                    first_request.destination_id,
                    adapter_key=PUBLICATION_FIXTURE_KEY,
                    credential_ref=f"renewed:{first_request.destination_id}",
                    now=utc_now(),
                )
                assert replacement.id != first_request.route_id
                await session.flush()
                persisted = await session.get_one(ControlRoute, replacement.id)
                persisted.qualified_at = utc_now()
        retry = f"/api/v1/distribution/platforms/{platforms[0]['id']}/retry-rejected"
        attempts = (await client.get(path + "/automatic")).json()
        en = next(a for a in attempts if a["destination_url"] == "https://first.test/en")
        assert en["can_retry"]
        assert not any(
            a["can_retry"] for a in attempts if a["attempt_state"] in {"published", "unknown"}
        )
        url = path + "/automatic/" + en["intent_id"] + "/retry"
        payload = {"attempt_id": en["attempt_id"], "send_number": en["send_number"]}
        assert (
            await client.post(url, headers=csrf(client), json={**payload, "send_number": 99})
        ).status_code == 409
        assert (await client.post(url, headers=csrf(client), json=payload)).status_code == 204
        assert (await client.post(url, headers=csrf(client), json=payload)).status_code == 409
        responses = await asyncio.gather(
            *(client.post(retry, headers=csrf(client)) for _ in range(2))
        )
        assert sorted(r.json() for r in responses) == [0, 1]
        for _ in range(3):
            await _tick(client)
        after = await states()
        changed = {url for url in before if before[url] != after[url]}
        assert changed == {"https://first.test/en", "https://first.test/sr-Latn"}
        assert all(after[url] == ("published", None) for url in changed)
        assert sends - counts == Counter({url: 1 for url in changed})
        first, retried = requests["https://first.test/en"]
        assert first.route_id != retried.route_id
        assert retried == replace(
            first, route_id=retried.route_id, credential_ref=f"renewed:{first.destination_id}"
        )

        # Наступил срок планового повтора для второй площадки.
        async with database_sessions.begin() as session:
            waiting = (await client.get(path + "/automatic")).json()
            [last] = [r for r in waiting if r["rejection"] == "permission"]
            job = (
                await session.scalars(
                    select(Job).where(
                        Job.kind == AUTOMATIC_DELIVERY_KIND,
                        Job.payload["intent_id"].as_string() == last["intent_id"],
                    )
                )
            ).one()
            assert job.available_at > utc_now() + timedelta(hours=5)
            job.available_at = utc_now()
        for _ in range(2):
            await _tick(client)
        after = await states()
        assert after["https://second.test/sr-Latn"] == ("published", None)
        assert after["https://second.test/en"] == ("unknown", None)
        assert sends - counts == Counter(
            {url: 1 for url in (*changed, "https://second.test/sr-Latn")}
        )

        second_retry = f"/api/v1/distribution/platforms/{platforms[1]['id']}/retry-rejected"
        assert (await client.post(second_retry, headers=csrf(client))).json() == 0
        async with database_sessions.begin() as session:
            limited = next(r for r in waiting if r["rejection"] == "rate_limited")
            await session.execute(
                update(Job)
                .where(
                    Job.kind == AUTOMATIC_DELIVERY_KIND,
                    Job.payload["intent_id"].as_string() == limited["intent_id"],
                )
                .values(available_at=utc_now())
            )
        await _tick(client)
        assert sends["https://second.test/ru"] == 1
