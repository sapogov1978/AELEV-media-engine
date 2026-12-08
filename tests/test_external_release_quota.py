import asyncio
from datetime import UTC, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from conftest import run_cli
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from test_development_release import _dispatch_due_publications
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
from aelev_media_engine.editorial import queues, review, service
from aelev_media_engine.publication import (
    approval,
    automatic_worker,
    external_quota,
    media_plan,
    schedule,
)
from aelev_media_engine.publication.automatic_schedule import enqueue_due_automatic_deliveries
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.publication.control_transport import ControlObservation
from aelev_media_engine.publication.models import PublicationDaySlot

pytestmark = pytest.mark.postgres
_QUOTA = "/api/v1/distribution/external-quota"
_DISTRIBUTION = "/api/v1/distribution"


class _QuotaPublisher(PublicationFixturePublisher):
    absent_attempt: UUID | None = None

    async def lookup(
        self, request: AutomaticDeliveryRequest, provider_reference: str | None
    ) -> ControlObservation:
        if request.attempt_id == self.absent_attempt:
            self.absent_attempt = None
            return ControlObservation(
                attempt_id=request.attempt_id,
                destination_url=request.destination_url,
                state="absent",
            )
        return await super().lookup(request, provider_reference)


@pytest.mark.parametrize(
    ("timezone", "reset_at", "next_reset_at"),
    [
        ("Europe/Belgrade", "2026-03-29T22:00:00Z", "2026-03-30T22:00:00Z"),
        ("America/Havana", "2025-11-02T04:00:00Z", "2025-11-03T05:00:00Z"),
        ("America/Havana", "2025-03-09T05:00:00Z", "2025-03-10T04:00:00Z"),
    ],
    ids=["after-spring-forward", "repeated-midnight", "skipped-midnight"],
)
async def test_external_quota_is_atomic_per_material_and_keeps_the_original_deadline(
    publication_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
    timezone: str,
    reset_at: str,
    next_reset_at: str,
) -> None:
    client = publication_client
    publisher = _QuotaPublisher()
    midnight = datetime.fromisoformat(reset_at)
    zone = ZoneInfo(timezone)
    day = (midnight - timedelta(minutes=5)).astimezone(zone).date()

    def hour(value: int, *, tomorrow: bool = False) -> datetime:
        return datetime.combine(day + timedelta(days=int(tomorrow)), time(value), zone).astimezone(
            UTC
        )

    now = hour(7)

    def current_time() -> datetime:
        return now

    for module in (
        service,
        review,
        queues,
        approval,
        automatic_worker,
        external_quota,
        schedule,
        media_plan,
    ):
        monkeypatch.setattr(module, "utc_now", current_time)
    assert (await client.get(_QUOTA)).status_code == 401
    queue_url = "/api/v1/content/external"
    assert (await client.get(queue_url)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    author = await _editorial_token(client, "quota-author")
    assert (await client.get(_QUOTA, headers=author)).status_code == 403
    assert (await client.get(queue_url, headers=author)).status_code == 200
    initial_quota = {"daily_limit": 2, "timezone": timezone}
    assert (await client.put(_QUOTA, headers=author, json=initial_quota)).status_code == 403
    for invalid_limit in (-1, 1.5, True, 2_147_483_648):
        assert (
            await client.put(
                _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": invalid_limit}
            )
        ).status_code == 422
    assert (
        await client.put(
            _QUOTA, headers=csrf(client), json={**initial_quota, "timezone": "Belgrade"}
        )
    ).status_code == 422
    default = (await client.get(_QUOTA)).json()
    assert default["daily_limit"] == 2 and default["timezone"] == "Europe/Belgrade"
    zero_limit = await client.put(
        _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": 0}
    )
    assert zero_limit.status_code == 200, zero_limit.text
    with pytest.raises(AssertionError, match="Нельзя удалить действующие настройки"):
        run_cli(migrated_schema, "alembic", "downgrade", "0022_manual_publication")
    configured = await client.put(_QUOTA, headers=csrf(client), json=initial_quota)
    assert configured.status_code == 200, configured.text
    assert configured.json() == {**initial_quota, "used": 0, "resets_at": reset_at}
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    await _qualify_fixture_routes(database_sessions, platform)

    async def prepare(
        name: str, published_at: datetime | None, *, own_at: datetime | None = None
    ) -> str:
        if own_at is not None:
            draft_id = await _new_draft(client, f"Собственный пост {name}.")
        else:
            created = await client.post(
                "/api/v1/content/external",
                headers=csrf(client),
                json={
                    "language": "ru",
                    "material_language": "en",
                    "text": f"Комментарий к внешней публикации {name}.",
                    "url": f"https://original.test/{name}",
                    "published_at": published_at.isoformat() if published_at is not None else None,
                },
            )
            assert created.status_code == 201, created.text
            draft_id = str(created.json()["id"])
        await _approve_texts(client, database_sessions, draft_id)
        preview = await _choose(client, draft_id, 0, [platform["name"]])
        approved = await _confirm(client, draft_id, preview["preview_token"])
        path = f"{_DISTRIBUTION}/{draft_id}"
        data = {"approval_id": str(approved["id"])}
        if own_at is not None:
            data["scheduled_at"] = own_at.isoformat()
        scheduled = await client.put(f"{path}/schedule", headers=csrf(client), json=data)
        if published_at is None and own_at is None:
            assert scheduled.status_code == 409
        else:
            assert scheduled.status_code == 200, scheduled.text
        if published_at is not None:
            assert datetime.fromisoformat(
                scheduled.json()["expires_at"]
            ) == published_at + timedelta(days=14)
            assert scheduled.json()["scheduled_at"] is None
        return path + "/automatic"

    async def tick() -> None:
        await _dispatch_due_publications(database_sessions, publisher, now)

    async def attempt_states(path: str, reader: AsyncClient = client) -> set[str | None]:
        response = await reader.get(path)
        assert response.status_code == 200, response.text
        statuses = response.json()
        assert isinstance(statuses, list) and len(statuses) in {0, 3}
        return {item["attempt_state"] for item in statuses} or {None}

    await prepare("undated", None)
    origin = now - timedelta(days=1)
    candidates = [await prepare(name, origin) for name in ("first", "second", "third")]
    assert (await client.get(_QUOTA)).json()["used"] == 0
    async with database_sessions.begin() as session:
        await enqueue_due_automatic_deliveries(
            session, now, 9, adapter_keys=frozenset({PUBLICATION_FIXTURE_KEY})
        )
    for instant in (hour(11), hour(17)):
        now = instant
        await asyncio.gather(tick(), tick())
    states = [await attempt_states(path) for path in candidates]
    assert (
        states.count({"accepted"}) == 1
        and states.count({"published"}) == 1
        and states.count({None}) == 1
    )
    rejected = candidates[states.index({None})]
    assert (await client.get(_QUOTA)).json()["used"] == 2
    assert len(publisher.sent) == 6
    assert len({request.source_url for request in publisher.sent}) == 2
    assert {request.language.value for request in publisher.sent} == {"en", "ru", "sr-Latn"}
    assert {request.source_attribution for request in publisher.sent} == {"link"}
    absence = publisher.sent[-1].attempt_id
    publisher.absent_attempt = absence
    await tick()
    assert len(publisher.sent) == 6

    stopped = await client.put(
        _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": 0}
    )
    assert stopped.status_code == 200 and stopped.json()["daily_limit"] == 0
    assert stopped.json()["used"] == 2
    with pytest.raises(AssertionError, match="Предыдущая схема не поддерживает языки"):
        run_cli(migrated_schema, "alembic", "downgrade", "0033_publication_accounts")
    fourth = await prepare("fourth", origin)
    own = await prepare("own", None, own_at=now)
    await tick()
    assert await attempt_states(fourth) == {None}
    assert await attempt_states(own) == {"accepted"}

    now += timedelta(minutes=1)
    await tick()
    assert await attempt_states(rejected) == {None}
    assert sum(request.attempt_id == absence for request in publisher.sent) == 1
    now += timedelta(minutes=1)
    await tick()
    assert sum(request.attempt_id == absence for request in publisher.sent) == 2
    assert (await client.get(_QUOTA)).json()["used"] == 2

    increased = await client.put(
        _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": 4}
    )
    assert increased.status_code == 200 and increased.json()["used"] == 2
    # Планировщик распределяет две добавленные публикации по остатку дневного окна.
    await tick()
    async with database_sessions() as session:
        remaining = list(
            await session.scalars(
                select(PublicationDaySlot.slot_at)
                .where(
                    PublicationDaySlot.started_at.is_(None),
                    PublicationDaySlot.day == day,
                )
                .order_by(PublicationDaySlot.slot_at)
            )
        )
    view = (
        await client.get("/api/v1/content/media-plan", params={"platform_id": platform["id"]})
    ).json()
    assert len(remaining) == 2 and now < remaining[0] < remaining[1] < hour(20), (
        now,
        remaining,
        view["days"][0],
        view["unscheduled"],
    )
    for instant in remaining:
        now = instant
        await tick()
    assert await attempt_states(rejected) in ({"accepted"}, {"published"})
    assert await attempt_states(fourth) in ({"accepted"}, {"published"})
    assert (await client.get(_QUOTA)).json()["used"] == 4
    reduced = await client.put(
        _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": 1}
    )
    assert reduced.status_code == 200 and reduced.json()["used"] == 4

    pending = [await prepare(name, origin) for name in ("next-day", "delayed")]
    expiring_at = midnight - timedelta(seconds=30)
    expiring = await prepare("expiring", expiring_at - timedelta(days=14))
    own_after_restart = [
        await prepare(name, None, own_at=midnight) for name in ("own-first", "own-second")
    ]
    await tick()
    assert await attempt_states(expiring) == {None}
    carry_over = next(
        request.attempt_id
        for request in publisher.sent
        if request.source_url == publisher.sent[-1].source_url
    )
    publisher.absent_attempt = carry_over
    now = expiring_at
    await tick()
    assert not any(
        request.source_url == "https://original.test/expiring" for request in publisher.sent
    )
    expiry = (await client.get(expiring)).json()
    assert expiry == []
    queue = (await client.get(queue_url)).json()
    assert queue["quota"] == (await client.get(_QUOTA)).json()
    assert queue["candidates"] == []
    state_by_url = {item["url"]: item["state"] for item in queue["items"]}
    assert state_by_url["https://original.test/expiring"] == "expired"
    assert state_by_url["https://original.test/undated"] == "date_unknown"
    assert state_by_url["https://original.test/next-day"] == "reviewed"
    assert state_by_url["https://original.test/fourth"] == "release_started"
    assert "https://original.test/own" not in state_by_url

    now = midnight + timedelta(minutes=1)
    restarted_app = create_app(
        migrated_schema,
        control_adapters={},
        automatic_adapters={PUBLICATION_FIXTURE_KEY: publisher},
    )
    async with (
        restarted_app.router.lifespan_context(restarted_app),
        AsyncClient(
            transport=ASGITransport(app=restarted_app), base_url=str(client.base_url)
        ) as restarted,
    ):
        await login(restarted, "owner", _OWNER_PASSWORD)
        restarted_quota = (await restarted.get(_QUOTA)).json()
        assert restarted_quota == {
            "daily_limit": 1,
            "timezone": timezone,
            "used": 0,
            "resets_at": next_reset_at,
        }
        await tick()
        assert sum(request.attempt_id == carry_over for request in publisher.sent) == 2
        assert (await restarted.get(_QUOTA)).json()["used"] == 0
        now = hour(14, tomorrow=True)
        await tick()
        states = [await attempt_states(path, restarted) for path in pending]
        assert states.count({"accepted"}) == 1 and states.count({None}) == 1
        assert [await attempt_states(path, restarted) for path in own_after_restart] == [
            {"published"},
            {"published"},
        ]
        assert not any(
            request.source_url == "https://original.test/expiring" for request in publisher.sent
        )
        assert (await restarted.get(_QUOTA)).json()["used"] == 1
