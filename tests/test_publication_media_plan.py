from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from test_editorial_api import _editorial_token
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_publication_targets import publication_client as publication_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial import review, service
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.job_models import Job
from aelev_media_engine.publication import (
    approval,
    automatic_worker,
    expired,
    external_quota,
    media_plan,
    schedule,
)
from aelev_media_engine.publication.automatic_schedule import enqueue_due_automatic_deliveries
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_route_models import ControlRoute
from aelev_media_engine.publication.control_routes import propose_control_route
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.models import (
    ExternalRelease,
    ManualDeliveryAttempt,
    ManualDeliveryState,
    PublicationApproval,
)
from aelev_media_engine.publication.publisher_runtime import configure_publication_runtime
from aelev_media_engine.publication.schemas import Target
from aelev_media_engine.scheduling import schedule_for
from aelev_media_engine.worker import Clock, run_batch

pytestmark = pytest.mark.postgres
_PLAN = "/api/v1/content/media-plan"


def _plan(platform: dict[str, Any]) -> str:
    return f"{_PLAN}?platform_id={platform['id']}"


def _set_clock(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    for module in (
        service,
        review,
        approval,
        external_quota,
        schedule,
        media_plan,
        automatic_worker,
        expired,
    ):
        monkeypatch.setattr(module, "utc_now", clock)


async def _register_platform(
    client: AsyncClient, sessions: Sessions, name: str, slug: str
) -> dict[str, Any]:
    platform = await _register(client, _platform(name, slug))
    await _qualify_fixture_routes(sessions, platform)
    return platform


async def _schedule(
    client: AsyncClient,
    draft_id: str,
    platform: dict[str, Any],
    *,
    at: datetime | None = None,
    version: int = 0,
) -> UUID:
    preview = await _choose(client, draft_id, version, [platform["name"]])
    decision = await _confirm(client, draft_id, preview["preview_token"])
    response = await client.put(
        f"/api/v1/distribution/{draft_id}/schedule",
        headers=csrf(client),
        json={
            "approval_id": decision["id"],
            "scheduled_at": None if at is None else at.isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    assert len(response.json()["automatic_targets"]) == 3
    return UUID(decision["id"])


async def _external(
    client: AsyncClient, sessions: Sessions, label: str, published_at: datetime
) -> str:
    result = await client.post(
        "/api/v1/content/external",
        headers=csrf(client),
        json={
            "language": "ru",
            "material_language": "en",
            "text": f"Разбор материала {label}.",
            "url": f"https://original.test/{label}",
            "published_at": published_at.isoformat(),
        },
    )
    assert result.status_code == 201, result.text
    draft_id = str(result.json()["id"])
    await _approve_texts(client, sessions, draft_id)
    return draft_id


async def _deliver(
    sessions: Sessions,
    publisher: PublicationFixturePublisher,
    clock: Clock,
    *,
    max_jobs: int = 20,
) -> None:
    runtime = configure_publication_runtime(
        sessions, {}, control_adapters={}, automatic_adapters={PUBLICATION_FIXTURE_KEY: publisher}
    )
    await run_batch(
        sessions,
        runtime.handlers,
        clock=clock,
        max_jobs=max_jobs,
        schedule_due=schedule_for(
            runtime.handlers, automatic_adapter_keys=runtime.automatic_adapter_keys
        ),
    )


async def test_expired_post_rejoins_the_approved_queue_and_reaches_the_feed(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = publication_client
    now = datetime(2026, 12, 7, 20, 49, 30, tzinfo=UTC)

    def clock() -> datetime:
        return now

    _set_clock(monkeypatch, clock)
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    read_only = await _editorial_token(client, "another-author")
    platform = await _register_platform(client, database_sessions, "Площадка ленты", "feed")
    other = await _register_platform(client, database_sessions, "Другая площадка", "other")
    original = now - timedelta(days=14) + timedelta(minutes=5)
    draft_id = await _external(client, database_sessions, "истёкший", original)
    approval_id = await _schedule(client, draft_id, platform)
    payload = {"approval_id": str(approval_id)}
    requeue_path = f"/api/v1/content/{draft_id}/requeue"
    archives = "/api/v1/content/expired"
    feed = "/api/v1/content/feed"
    approved_posts = "/api/v1/content?source_group=external&release_approved=true"
    assert (await client.get(archives)).json() == []
    assert (await client.post(requeue_path, headers=csrf(client), json=payload)).status_code == 409

    async with database_sessions.begin() as session:
        await enqueue_due_automatic_deliveries(
            session, now, 20, adapter_keys={PUBLICATION_FIXTURE_KEY}
        )
    now += timedelta(minutes=10)

    class TimedPublisher(PublicationFixturePublisher):
        async def lookup(
            self, request: AutomaticDeliveryRequest, provider_reference: str | None
        ) -> ControlObservation:
            observed = await super().lookup(request, provider_reference)
            if request.language == "en":
                return observed.model_copy(update={"published_at": now - timedelta(hours=15)})
            return observed

    publisher = TimedPublisher()
    await _deliver(database_sessions, publisher, clock)
    async with database_sessions() as session:
        states = await session.scalars(
            select(Job.state).where(Job.kind == automatic_worker.AUTOMATIC_DELIVERY_KIND)
        )
        assert list(states) == []
    assert not publisher.sent
    assert (await client.get(approved_posts)).json() == []
    expired_page = await client.get(archives, params={"include_total": True})
    assert expired_page.headers["X-Total-Count"] == "1"
    [item] = expired_page.json()
    assert item["id"] == draft_id
    assert datetime.fromisoformat(item["expires_at"]) == original + timedelta(days=14)
    assert (await client.get(archives, headers=read_only)).json() == [item]
    assert (await client.post(requeue_path, headers=read_only, json=payload)).status_code == 403
    wrong = await client.post(
        requeue_path, headers=csrf(client), json={"approval_id": str(uuid4())}
    )
    assert wrong.status_code == 409, wrong.text
    restored = await client.post(requeue_path, headers=csrf(client), json=payload)
    assert restored.status_code == 204, restored.text
    assert (await client.post(requeue_path, headers=csrf(client), json=payload)).status_code == 409
    assert (await client.get(archives)).json() == []
    assert [item["id"] for item in (await client.get(approved_posts)).json()] == [draft_id]
    schedule_path = f"/api/v1/distribution/{draft_id}/schedule"
    saved = (await client.get(schedule_path)).json()
    assert saved["approval_id"] == str(approval_id) and saved["approval_current"]
    assert datetime.fromisoformat(saved["expires_at"]) == now + timedelta(days=14)
    async with database_sessions() as session:
        assert (await session.get_one(Draft, UUID(draft_id))).published_at == original
    forecast = (await client.get(_plan(platform))).json()
    assert any(
        entry["draft_id"] == draft_id for day in forecast["days"] for entry in day["entries"]
    )

    now = datetime(2026, 12, 8, 13, tzinfo=UTC)
    await _deliver(database_sessions, publisher, clock)
    assert len(publisher.sent) == 3
    delete_path = f"/api/v1/channels/{platform['id']}?version={platform['version']}"
    blocked = await client.delete(delete_path, headers=csrf(client))
    assert blocked.status_code == 409 and "Отправка ещё не завершена" in blocked.text
    assert (await client.get(feed)).json()["posts"] == []
    now += timedelta(minutes=1)
    await _deliver(database_sessions, publisher, clock)
    posts = (await client.get(feed)).json()["posts"]
    assert len(posts) == 3
    assert {item["platform_name"] for item in posts} == {platform["name"]}
    assert posts[-1]["language"] == "en"
    assert (await client.get(feed, params={"platform_id": other["id"]})).json()["posts"] == []
    filters = {
        "platform_id": platform["id"],
        "from_date": "2026-12-08",
        "to_date": "2026-12-08",
        "search": "РАЗБОР",
    }
    filtered = await client.get(feed, params={**filters, "include_total": True})
    assert filtered.headers["X-Total-Count"] == "1"
    [published] = filtered.json()["posts"]
    past_end = await client.get(feed, params={"include_total": True, "offset": 3})
    assert past_end.headers["X-Total-Count"] == "3" and past_end.json()["posts"] == []
    assert published["language"] == "ru" and "истёкший" in published["text"]
    [previous_day] = (await client.get(feed, params={"to_date": "2026-12-07"})).json()["posts"]
    assert previous_day == posts[-1]
    assert (await client.get(feed, params={"search": "%"})).json()["posts"] == []
    assert (
        await client.get(feed, params={"from_date": "2026-12-08", "to_date": "2026-12-07"})
    ).status_code == 422
    now += timedelta(days=15)
    assert (await client.get(archives)).json() == []
    assert (await client.post(requeue_path, headers=csrf(client), json=payload)).status_code == 409
    assert (await client.delete(delete_path, headers=csrf(client))).status_code == 204
    history = (await client.get(feed, params={"platform_id": platform["id"]})).json()
    assert history["posts"] == posts
    assert any(p["name"] == "Площадка ленты (удалена)" for p in history["platforms"])


@asynccontextmanager
async def _restart(
    settings: Settings, publisher: PublicationFixturePublisher, base_url: str
) -> AsyncIterator[AsyncClient]:
    app = create_app(
        settings, control_adapters={}, automatic_adapters={PUBLICATION_FIXTURE_KEY: publisher}
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url=base_url) as client,
    ):
        await login(client, "owner", _OWNER_PASSWORD)
        yield client


async def _store_legacy_manual_delivery(
    sessions: Sessions,
    approval_id: UUID,
    at: datetime,
    *,
    states: dict[str, ManualDeliveryState],
    public_url: str | None = None,
) -> None:
    async with sessions.begin() as session:
        saved = await session.get_one(PublicationApproval, approval_id)
        saved.targets = [
            {**item, "mode": "manual", "route_id": None, "route_version": None}
            for item in saved.targets
        ]
        for item in saved.targets:
            target = Target.model_validate(item)
            state = states.get(target.language)
            if state is None:
                continue
            started = state != "cancelled"
            session.add(
                ManualDeliveryAttempt(
                    id=uuid4(),
                    draft_id=saved.draft_id,
                    approval_id=saved.id,
                    destination_id=target.destination_id,
                    destination_url=target.url,
                    destination_url_digest=sha256(target.url.encode()).digest(),
                    state=state,
                    started_by=saved.editor_id if started else None,
                    started_at=at if started else None,
                    publication_url=public_url if state == "published" else None,
                )
            )


async def test_media_plan_uses_recorded_releases_and_predicts_separate_daily_quota(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = publication_client
    now = datetime(2026, 3, 29, 12, 15, tzinfo=UTC)

    def clock() -> datetime:
        return now

    _set_clock(monkeypatch, clock)
    publisher = PublicationFixturePublisher()
    assert (await client.get(_PLAN + "/platforms")).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    author = await _editorial_token(client, "plan-author")
    assert (await client.get(_PLAN + "/platforms", headers=author)).status_code == 403
    platform = await _register_platform(
        client, database_sessions, "Редакционная площадка", "editorial"
    )
    alternate = await _register_platform(client, database_sessions, "Вторая площадка", "alternate")
    assert (await client.get(_PLAN)).status_code == 422
    for invalid_date in ("0001-01-01", "9999-12-18", "9999-12-31"):
        invalid = await client.get(f"{_plan(platform)}&start_date={invalid_date}")
        assert invalid.status_code == 422, invalid.text
        assert invalid.json()["detail"] == "Укажите дату, для которой доступны все 14 дней плана"
    last_window = await client.get(_plan(platform) + "&start_date=9999-12-17")
    assert last_window.status_code == 200, last_window.text
    assert last_window.json()["days"][-1]["date"] == "9999-12-30"

    quota = await client.put(
        "/api/v1/distribution/external-quota",
        headers=csrf(client),
        json={"daily_limit": 1, "timezone": "Europe/Belgrade"},
    )
    assert quota.status_code == 200, quota.text

    published = await _external(client, database_sessions, "published", now - timedelta(days=2))
    await _schedule(client, published, platform)
    await _deliver(database_sessions, publisher, clock, max_jobs=1)
    [sent] = publisher.sent

    expiring = await _external(
        client, database_sessions, "expiring", now - timedelta(days=14) + timedelta(hours=1)
    )
    await _schedule(client, expiring, platform)
    waiting = await _external(client, database_sessions, "waiting", now - timedelta(hours=2))
    await _schedule(client, waiting, alternate)

    own = await _new_draft(client, "Собственный пост по расписанию.")
    await _approve_texts(client, database_sessions, own)
    await _schedule(client, own, platform, at=now + timedelta(minutes=15))
    own_other = await _new_draft(client, "Второй собственный пост.")
    await _approve_texts(client, database_sessions, own_other)
    await _schedule(client, own_other, alternate, at=now + timedelta(minutes=30))

    response = await client.get(_plan(platform))
    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan["timezone"] == "Europe/Belgrade"
    assert len(plan["days"]) == 14
    first, second, *_ = plan["days"]
    assert first["date"] == "2026-03-29"
    assert first["external"] == {"limit": 1, "used": 1, "forecast": 0}
    assert second["date"] == "2026-03-30"
    assert second["external"] == {"limit": 1, "used": 0, "forecast": 0}
    actual, first_own = first["entries"]
    other_plan = (await client.get(_plan(alternate))).json()
    [second_own] = other_plan["days"][0]["entries"]
    assert other_plan["days"][0]["external"]["used"] == 0
    assert other_plan["days"][1]["external"]["forecast"] == 1
    assert actual["draft_id"] == published
    assert actual["timing"] == "started" and actual["started_at"] == "2026-03-29T12:15:00Z"
    assert [row["attempt_id"] for row in actual["destinations"] if row["state"] == "accepted"] == [
        str(sent.attempt_id)
    ]
    assert first_own["draft_id"] == own and first_own["timing"] == "scheduled"
    assert second_own["draft_id"] == own_other and second_own["timing"] == "scheduled"
    assert {row["platform"] for row in second_own["destinations"]} == {alternate["name"]}
    assert {row["language"]: row["title"] for row in first_own["destinations"]} == {
        "ru": "Заголовок",
        "en": "Headline en",
        "sr-Latn": "Headline sr-Latn",
    }
    [forecast] = other_plan["days"][1]["entries"]
    assert forecast["draft_id"] == waiting and forecast["timing"] == "forecast"
    assert forecast["scheduled_at"] == "2026-03-30T12:00:00Z" and forecast["started_at"] is None
    [blocked] = plan["unscheduled"]
    assert blocked["draft_id"] == expiring and blocked["blocker"] == "expires_before_slot"

    async with _restart(migrated_schema, publisher, str(client.base_url)) as reopened:
        assert (await reopened.get(_plan(platform))).json() == plan
        draft_url = f"/api/v1/content/{own_other}"
        draft = (await reopened.get(draft_url)).json()
        changed = await reopened.patch(
            draft_url,
            headers=csrf(reopened),
            json={
                "version": draft["version"],
                "language": "ru",
                "title": "Новый заголовок черновика",
                "text": "Новый текст черновика.",
            },
        )
        assert changed.status_code == 200, changed.text
        with_edit = (await reopened.get(_plan(alternate))).json()
        stale_schedule = next(
            entry for entry in with_edit["days"][0]["entries"] if entry["draft_id"] == own_other
        )
        assert stale_schedule["blocker"] is not None
        assert stale_schedule["destinations"] == second_own["destinations"]

        now += timedelta(hours=12)
        await _deliver(database_sessions, publisher, clock)
        response = await reopened.get(_plan(platform) + "&start_date=2026-03-29")
        assert response.status_code == 200, response.text
        history = response.json()
        historical_first, current_day, *_ = history["days"]
        assert any(
            row["attempt_id"] == str(sent.attempt_id) and row["state"] == "published"
            for row in historical_first["entries"][0]["destinations"]
        )
        assert current_day["date"] == second["date"]
        assert current_day["external"] == {"limit": 1, "used": 0, "forecast": 0}
        recorded = {entry["draft_id"]: entry for entry in current_day["entries"]}
        assert set(recorded) == {published, own}
        assert {entry["timing"] for entry in recorded.values()} == {"started"}
        assert any(
            entry["draft_id"] == expiring and entry["blocker"] == "expired"
            for entry in history["unscheduled"]
        )
        assert all(
            request.source_url != "https://original.test/expiring" for request in publisher.sent
        )


async def test_media_plan_forecasts_only_ready_approved_routes(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 4, 9, tzinfo=UTC)

    def clock() -> datetime:
        return now

    _set_clock(monkeypatch, clock)
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Первая площадка", "editorial"))
    routes = await _qualify_fixture_routes(database_sessions, platform)
    unavailable = next(item["id"] for item in platform["destinations"] if item["language"] == "ru")
    draft = await _external(client, database_sessions, "partly-ready", now - timedelta(hours=1))
    approval_id = await _schedule(client, draft, platform)
    own = await _new_draft(client, "Собственный пост по расписанию.")
    await _approve_texts(client, database_sessions, own)
    await _schedule(client, own, platform, at=now + timedelta(hours=10))
    async with database_sessions.begin() as session:
        route = await session.get_one(ControlRoute, routes[unavailable])
        route.qualified_at = None

    current_approval = (await client.get(f"/api/v1/approvals/{draft}")).json()["approval"]
    assert current_approval["id"] == str(approval_id) and current_approval["current"]
    response = await client.get(_plan(platform))
    assert response.status_code == 200, response.text
    today = response.json()["days"][0]
    assert today["external"] == {"limit": 2, "used": 0, "forecast": 1}
    forecast = next(item for item in today["entries"] if item["draft_id"] == draft)
    assert forecast["timing"] == "forecast" and forecast["blocker"] is None
    assert {target["language"] for target in forecast["destinations"]} == {"en", "sr-Latn"}

    publisher = PublicationFixturePublisher()
    now = datetime.fromisoformat(forecast["scheduled_at"])
    await _deliver(database_sessions, publisher, clock)
    assert {request.destination_url for request in publisher.sent} == {
        "https://editorial.test/en",
        "https://editorial.test/sr-Latn",
    }
    async with database_sessions.begin() as session:
        for route_id in routes.values():
            route = await session.get_one(ControlRoute, route_id)
            route.qualified_at = None
    response = await client.get(_plan(platform))
    assert response.status_code == 200, response.text
    today = response.json()["days"][0]
    assert today["external"] == {"limit": 2, "used": 1, "forecast": 0}
    by_draft = {item["draft_id"]: item for item in today["entries"] if item["destinations"]}
    assert by_draft[draft]["timing"] == "started"
    assert {target["state"] for target in by_draft[draft]["destinations"]} == {"accepted"}
    blocked = next(item for item in today["entries"] if item["draft_id"] == own)
    assert blocked["blocker"] == "automatic_route_unavailable"
    assert blocked["destinations"] == []


async def test_external_post_waits_on_one_platform_while_another_releases_it(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 4, 9, tzinfo=UTC)

    def clock() -> datetime:
        return now

    _set_clock(monkeypatch, clock)
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    ready = await _register_platform(client, database_sessions, "Готовая площадка", "ready")
    waiting = await _register(client, _platform("Вторая площадка", "waiting"))
    routes = await _qualify_fixture_routes(database_sessions, waiting)
    draft = await _external(client, database_sessions, "two-platforms", now - timedelta(hours=1))
    selection = await _choose(client, draft, 0, [ready["name"], waiting["name"]])
    await _confirm(client, draft, selection["preview_token"])
    async with database_sessions.begin() as session:
        for route_id in routes.values():
            route = await session.get_one(ControlRoute, route_id)
            route.qualified_at = None

    first_day = (await client.get(_plan(ready))).json()["days"][0]
    assert [entry["draft_id"] for entry in first_day["entries"]] == [draft]
    plan = (await client.get(_plan(waiting))).json()
    assert all(day["entries"] == [] for day in plan["days"])
    [blocked] = plan["unscheduled"]
    assert blocked["draft_id"] == draft and blocked["blocker"] == "automatic_route_unavailable"

    now = datetime.fromisoformat(first_day["entries"][0]["scheduled_at"])
    await _deliver(database_sessions, PublicationFixturePublisher(), clock)
    first_day = (await client.get(_plan(ready))).json()["days"][0]
    assert first_day["entries"][0]["timing"] == "started"
    assert first_day["external"]["used"] == 1
    async with database_sessions.begin() as session:
        for route_id in routes.values():
            route = await session.get_one(ControlRoute, route_id)
            route.qualified_at = now
    plan = (await client.get(_plan(waiting))).json()
    [pending] = plan["days"][0]["entries"]
    assert pending["draft_id"] == draft and pending["timing"] == "forecast"
    assert {t["state"] for t in pending["destinations"]} == {"pending"}
    assert plan["days"][0]["external"]["used"] == 0
    now = datetime.fromisoformat(pending["scheduled_at"])
    publisher = PublicationFixturePublisher()
    await _deliver(database_sessions, publisher, clock)
    assert {r.destination_url for r in publisher.sent} == {
        t["url"] for t in pending["destinations"]
    }


async def test_media_plan_reads_approved_queue_before_destinations_and_routes_are_ready(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 4, 9, tzinfo=UTC)

    def clock() -> datetime:
        return now

    _set_clock(monkeypatch, clock)
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    no_destination = await _external(
        client, database_sessions, "choose-destinations", now - timedelta(hours=2)
    )
    preview = (await client.get(f"/api/v1/approvals/{no_destination}")).json()
    without_targets = await _confirm(client, no_destination, preview["preview_token"])
    assert without_targets["targets"] == []

    platform = await _register(client, _platform("Площадка редакции", "editorial"))
    async with database_sessions.begin() as session:
        await propose_control_route(
            session,
            UUID(platform["destinations"][0]["id"]),
            adapter_key=PUBLICATION_FIXTURE_KEY,
            credential_ref="fixture:unverified",
            now=now,
        )
    no_route = await _external(client, database_sessions, "waiting-route", now - timedelta(hours=1))
    selected = await _choose(client, no_route, 0, [platform["name"]])
    without_routes = await _confirm(client, no_route, selected["preview_token"])
    assert without_routes["targets"]
    assert all(not target.get("route_id") for target in without_routes["targets"])

    before = await client.get(_plan(platform))
    assert before.status_code == 200, before.text
    waiting = {entry["draft_id"]: entry for entry in before.json()["unscheduled"]}
    assert no_destination not in waiting
    assert waiting[no_route]["approval_id"] == without_routes["id"]
    assert waiting[no_route]["blocker"] == "automatic_route_unavailable"
    assert waiting[no_route]["destinations"] == []
    assert before.json()["days"][0]["external"]["forecast"] == 0

    await _qualify_fixture_routes(database_sessions, platform)
    qualified = await client.get(_plan(platform))
    assert qualified.status_code == 200, qualified.text
    today = qualified.json()["days"][0]
    assert today["external"]["forecast"] == 1
    [forecast] = today["entries"]
    assert forecast["draft_id"] == no_route and forecast["approval_id"] == without_routes["id"]
    assert forecast["timing"] == "forecast" and forecast["blocker"] is None
    assert {target["language"] for target in forecast["destinations"]} == {"ru", "en", "sr-Latn"}
    assert qualified.json()["unscheduled"] == []

    publisher = PublicationFixturePublisher()
    now = datetime.fromisoformat(forecast["scheduled_at"])
    await _deliver(database_sessions, publisher, clock)
    assert len(publisher.sent) == 3
    assert {request.source_url for request in publisher.sent} == {
        "https://original.test/waiting-route"
    }
    recorded = await client.get(_plan(platform))
    assert recorded.status_code == 200, recorded.text
    [started] = recorded.json()["days"][0]["entries"]
    assert started["approval_id"] == without_routes["id"] and started["timing"] == "started"


async def test_media_plan_keeps_legacy_attempts_but_skips_unstarted_manual_targets(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 4, 9, tzinfo=UTC)
    _set_clock(monkeypatch, lambda: now)
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    original = await _register_platform(
        client, database_sessions, "Первая площадка", "same-account"
    )
    alias = await _register_platform(client, database_sessions, "Вторая площадка", "same-account")
    draft_id = await _new_draft(client, "Заметка для общего аккаунта.")
    unused = await _new_draft(client, "Запланированный старый черновик.")
    for draft in (draft_id, unused):
        await _approve_texts(client, database_sessions, draft)
    published_url = "https://same-account.test/posts/first"
    old_approval = await _schedule(client, draft_id, original, at=now)
    await _store_legacy_manual_delivery(
        database_sessions,
        old_approval,
        now,
        states={"ru": "published", "en": "started"},
        public_url=published_url,
    )
    unused_approval = await _schedule(client, unused, original, at=now)
    await _store_legacy_manual_delivery(
        database_sessions, unused_approval, now, states={"ru": "cancelled"}
    )

    def plan_entries(plan: dict[str, Any]) -> list[Any]:
        entries = [entry for day in plan["days"] for entry in day["entries"]]
        entries.extend(plan["unscheduled"])
        return entries

    initial = await client.get(_plan(original))
    assert initial.status_code == 200, initial.text
    [historic] = plan_entries(initial.json())
    assert historic["draft_id"] == draft_id
    stored = {target["language"]: target for target in historic["destinations"]}
    assert set(stored) == {"ru", "en"}
    assert stored["ru"]["state"] == "published" and stored["ru"]["publication_url"] == published_url
    assert stored["en"]["state"] == "started" and stored["en"]["publication_url"] is None
    assert {target["mode"] for target in stored.values()} == {"manual"}
    schedule_path = f"/api/v1/distribution/{draft_id}/schedule"
    previous_schedule = await client.get(schedule_path)
    assert previous_schedule.status_code == 200, previous_schedule.text
    history = previous_schedule.json()["destinations"]
    previous_attempts = {item["language"]: item for item in history}
    assert set(previous_attempts) == {"ru", "en"}
    assert previous_attempts["ru"]["state"] == "published"
    assert previous_attempts["ru"]["publication_url"] == published_url
    assert previous_attempts["en"]["state"] == "started"

    new_approval = await _schedule(client, draft_id, alias, at=now + timedelta(days=20), version=1)
    reapproved_schedule = await client.get(schedule_path)
    assert reapproved_schedule.status_code == 200, reapproved_schedule.text
    reapproved = reapproved_schedule.json()
    assert reapproved["approval_current"] and reapproved["approval_id"] == str(new_approval)
    assert {item["language"]: item for item in reapproved["destinations"]} == previous_attempts
    assert {item["platform_name"] for item in reapproved["automatic_targets"]} == {alias["name"]}

    later_window = await client.get(f"{_plan(original)}&start_date=2026-12-05")
    assert later_window.status_code == 200, later_window.text
    [unresolved] = plan_entries(later_window.json())
    assert unresolved["draft_id"] == draft_id and unresolved["destinations"] == [stored["en"]]

    rescheduled = await client.put(
        schedule_path,
        headers=csrf(client),
        json={"approval_id": str(new_approval), "scheduled_at": now.isoformat()},
    )
    assert rescheduled.status_code == 200, rescheduled.text
    publisher = PublicationFixturePublisher()
    await _deliver(database_sessions, publisher, lambda: now)
    [sent] = publisher.sent
    assert sent.destination_url == "https://same-account.test/sr-Latn"
    result = await client.get(_plan(original))
    assert result.status_code == 200, result.text
    entries = plan_entries(result.json())
    assert {entry["draft_id"] for entry in entries} == {draft_id}
    [shown] = entries
    targets = {target["language"]: target for target in shown["destinations"]}
    assert [targets[language] for language in ("ru", "en")] == [
        stored[language] for language in ("ru", "en")
    ]
    assert set(targets) == {"ru", "en"}
    [alias_entry] = plan_entries((await client.get(_plan(alias))).json())
    targets = {t["language"]: t for t in alias_entry["destinations"]}
    assert set(targets) == {"sr-Latn"}
    assert targets["sr-Latn"]["platform"] == alias["name"]
    assert targets["sr-Latn"]["mode"] == "automatic"


@pytest.mark.parametrize("overdue", [False, True], ids=["future", "overdue"])
async def test_media_plan_places_new_destinations_on_the_new_schedule_after_restart(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
    overdue: bool,
) -> None:
    first_release = datetime(2026, 12, 4, 9, tzinfo=UTC)
    now = first_release
    scheduled_time = first_release + timedelta(days=-1 if overdue else 1)

    def clock() -> datetime:
        return now

    _set_clock(monkeypatch, clock)
    publisher = PublicationFixturePublisher()
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    original = await _register_platform(client, database_sessions, "Первая площадка", "original")
    alternate = await _register_platform(client, database_sessions, "Вторая площадка", "alternate")
    first_draft = await _new_draft(client, "Пост для двух отдельных выпусков.")
    second_draft = await _new_draft(client, "Второй собственный пост.")
    for draft_id in (first_draft, second_draft):
        await _approve_texts(client, database_sessions, draft_id)

    old_approval = await _schedule(client, first_draft, original, at=first_release)
    public_url = "https://original.test/posts/one"
    await _store_legacy_manual_delivery(
        database_sessions,
        old_approval,
        first_release,
        states={"ru": "published"},
        public_url=public_url,
    )
    await _schedule(client, first_draft, alternate, at=scheduled_time, version=1)
    await _schedule(client, second_draft, original, at=scheduled_time)
    if not overdue:
        await _deliver(database_sessions, publisher, clock)
        assert not publisher.sent

    async with _restart(migrated_schema, publisher, str(client.base_url)) as reopened:
        plan_url = f"{_plan(original)}&start_date=2026-12-03"
        alternate_url = f"{_plan(alternate)}&start_date=2026-12-03"
        response = await reopened.get(plan_url)
        assert response.status_code == 200, response.text
        days = {day["date"]: day["entries"] for day in response.json()["days"]}
        [historic] = days["2026-12-04"]
        assert historic["draft_id"] == first_draft and historic["timing"] == "started"
        assert [
            (target["platform"], target["state"], target["publication_url"], target["title"])
            for target in historic["destinations"]
        ] == [(original["name"], "published", public_url, "Заголовок")]
        scheduled = {entry["draft_id"]: entry for entry in days[scheduled_time.date().isoformat()]}
        assert set(scheduled) == {second_draft}
        other_days = {
            day["date"]: day["entries"]
            for day in (await reopened.get(alternate_url)).json()["days"]
        }
        assert other_days["2026-12-04"] == []
        [on_alternate] = other_days[scheduled_time.date().isoformat()]
        scheduled[on_alternate["draft_id"]] = on_alternate
        for draft_id, platform in ((first_draft, alternate), (second_draft, original)):
            entry = scheduled[draft_id]
            assert entry["timing"] == "scheduled"
            assert entry["scheduled_at"] == scheduled_time.isoformat().replace("+00:00", "Z")
            assert entry["started_at"] is None
            assert {target["platform"] for target in entry["destinations"]} == {platform["name"]}

        now = first_release + timedelta(days=1, hours=2)
        await _deliver(database_sessions, publisher, clock)
        assert len(publisher.sent) == 6
        days = {
            day["date"]: day["entries"] for day in (await reopened.get(plan_url)).json()["days"]
        }
        assert days["2026-12-04"] == [historic]
        released = {entry["draft_id"]: entry for entry in days["2026-12-05"]}
        assert set(released) == {second_draft}
        other_days = {
            day["date"]: day["entries"]
            for day in (await reopened.get(alternate_url)).json()["days"]
        }
        [on_alternate] = other_days["2026-12-05"]
        released[on_alternate["draft_id"]] = on_alternate
        assert {entry["timing"] for entry in released.values()} == {"started"}
        for draft_id, platform in ((first_draft, alternate), (second_draft, original)):
            assert {target["platform"] for target in released[draft_id]["destinations"]} == {
                platform["name"]
            }


async def test_media_plan_uses_postgresql_midnight_in_a_repeated_hour(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = publication_client
    now = datetime(2026, 10, 25, 0, 20, tzinfo=UTC)

    def clock() -> datetime:
        return now

    _set_clock(monkeypatch, clock)
    publisher = PublicationFixturePublisher()
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register_platform(client, database_sessions, "Площадка редакции", "editorial")
    quota_path = "/api/v1/distribution/external-quota"
    quota = await client.put(
        quota_path, headers=csrf(client), json={"daily_limit": 2, "timezone": "Atlantic/Azores"}
    )
    assert quota.status_code == 200, quota.text

    recorded = await _external(client, database_sessions, "recorded", now - timedelta(days=1))
    approval_id = await _schedule(client, recorded, platform)
    # Историческая отправка была в первый из двух местных часов 00:00.
    await _store_legacy_manual_delivery(
        database_sessions,
        approval_id,
        now,
        states={"ru": "published"},
        public_url="https://archive.test/recorded",
    )
    async with database_sessions.begin() as session:
        session.add(ExternalRelease(draft_id=UUID(recorded), started_at=now))
    expires = await _external(
        client, database_sessions, "expires", now - timedelta(days=14) + timedelta(minutes=20)
    )
    await _schedule(client, expires, platform)
    fresh = await _external(client, database_sessions, "fresh", now - timedelta(hours=2))
    await _schedule(client, fresh, platform)

    path = _plan(platform) + "&start_date=2026-10-24"
    response = await client.get(path)
    assert response.status_code == 200, response.text
    previous_day, current_day, next_day, *_ = response.json()["days"]
    assert previous_day["external"] == {"limit": 2, "used": 0, "forecast": 0}
    assert previous_day["entries"] == []
    assert current_day["external"] == {"limit": 2, "used": 1, "forecast": 1}
    recorded_entry, forecast = current_day["entries"]
    assert recorded_entry["draft_id"] == recorded
    assert recorded_entry["started_at"] == "2026-10-25T00:20:00Z"
    assert forecast["draft_id"] == fresh and forecast["timing"] == "forecast"
    assert not next_day["entries"]
    assert any(
        row["draft_id"] == expires and row["blocker"] == "expires_before_slot"
        for row in response.json()["unscheduled"]
    )
    assert (await client.get(quota_path)).json()["used"] == current_day["external"]["used"]

    now = datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    await _deliver(database_sessions, publisher, clock)
    assert (await client.get(quota_path)).json()["used"] == 1
    now = datetime.fromisoformat(forecast["scheduled_at"])
    await _deliver(database_sessions, publisher, clock)
    after_release = (await client.get(path)).json()
    _, current_day, *_ = after_release["days"]
    assert current_day["external"] == {"limit": 2, "used": 2, "forecast": 0}
    assert [item["started_at"] for item in current_day["entries"]] == [
        "2026-10-25T00:20:00Z",
        forecast["scheduled_at"],
    ]
    [expired] = after_release["unscheduled"]
    assert expired["draft_id"] == expires and expired["blocker"] == "expired"
    assert all(request.source_url != "https://original.test/expires" for request in publisher.sent)
    assert (await client.get(quota_path)).json()["used"] == current_day["external"]["used"]
