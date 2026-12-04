from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from test_editorial_api import _author
from test_editorial_api import editorial_client as editorial_client
from test_publication_targets import (
    Sessions,
    _approve_texts,
    _choose,
    _confirm,
    _new_draft,
    _platform,
    _register,
)
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial import review, service
from aelev_media_engine.publication import approval, external_quota, manual_release, media_plan

pytestmark = pytest.mark.postgres
_PLAN = "/api/v1/content/media-plan"


async def test_media_plan_uses_recorded_releases_and_predicts_separate_daily_quota(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = editorial_client
    now = datetime(2026, 3, 29, 20, 15, tzinfo=UTC)

    def fixed_clock() -> datetime:
        return now

    for module in (service, review, approval, external_quota, manual_release, media_plan):
        monkeypatch.setattr(module, "utc_now", fixed_clock)

    assert (await client.get(_PLAN)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    author = await _author(client, "plan-author")
    assert (await client.get(_PLAN, headers=author)).status_code == 403
    for invalid_date in ("0001-01-01", "9999-12-18", "9999-12-31"):
        invalid = await client.get(f"{_PLAN}?start_date={invalid_date}")
        assert invalid.status_code == 422, invalid.text
        assert invalid.json()["detail"] == "Укажите дату, для которой доступны все 14 дней плана"
    last_window = await client.get(_PLAN + "?start_date=9999-12-17")
    assert last_window.status_code == 200, last_window.text
    assert last_window.json()["days"][-1]["date"] == "9999-12-30"

    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    other = await _register(client, _platform("Вторая площадка", "other"))
    quota = await client.put(
        "/api/v1/distribution/external-quota",
        headers=csrf(client),
        json={"daily_limit": 1, "timezone": "Europe/Belgrade"},
    )
    assert quota.status_code == 200, quota.text

    async def schedule(
        draft_id: str, name: str, *, scheduled_at: datetime | None = None
    ) -> list[str]:
        await _approve_texts(client, database_sessions, draft_id)
        preview = await _choose(client, draft_id, 0, [name])
        decision = await _confirm(client, draft_id, preview["preview_token"])
        response = await client.put(
            f"/api/v1/distribution/{draft_id}/schedule",
            headers=csrf(client),
            json={
                "approval_id": decision["id"],
                "scheduled_at": None if scheduled_at is None else scheduled_at.isoformat(),
            },
        )
        assert response.status_code == 200, response.text
        return [row["destination_id"] for row in response.json()["destinations"]]

    async def add_external(label: str, published_at: datetime) -> str:
        result = await client.post(
            "/api/v1/content/external",
            headers=csrf(client),
            json={
                "language": "ru",
                "material_language": "en",
                "text": f"Разбор материала {label}.",
                "url": f"https://original.example/{label}",
                "published_at": published_at.isoformat(),
            },
        )
        assert result.status_code == 201, result.text
        return str(result.json()["id"])

    published = await add_external("published", now - timedelta(days=2))
    destination_id, next_destination_id, *_ = await schedule(published, platform["name"])
    release_path = f"/api/v1/distribution/{published}/destinations/{destination_id}/manual"
    release = await client.post(release_path, headers=csrf(client))
    assert release.status_code == 200, release.text
    public_url = "https://editorial.test/posts/published"
    result = await client.put(
        release_path,
        headers=csrf(client),
        json={
            "attempt_id": release.json()["attempt_id"],
            "outcome": "published",
            "publication_url": public_url,
        },
    )
    assert result.status_code == 200, result.text

    expiring = await add_external("expiring", now - timedelta(days=14) + timedelta(hours=1))
    expires_destination, *_ = await schedule(expiring, platform["name"])
    waiting = await add_external("waiting", now - timedelta(hours=2))
    waiting_destination, *_ = await schedule(waiting, other["name"])

    own = await _new_draft(client, "Собственный пост по расписанию.")
    await schedule(own, platform["name"], scheduled_at=now + timedelta(minutes=15))
    own_other = await _new_draft(client, "Второй собственный пост.")
    await schedule(own_other, other["name"], scheduled_at=now + timedelta(minutes=30))

    response = await client.get(_PLAN)
    assert response.status_code == 200, response.text
    plan = response.json()
    assert plan["timezone"] == "Europe/Belgrade"
    assert len(plan["days"]) == 14
    assert plan["days"][0]["date"] == "2026-03-29"
    first, second, *_ = plan["days"]
    assert first["external"] == {"limit": 1, "used": 1, "forecast": 0}
    assert second["date"] == "2026-03-30"
    assert second["external"] == {"limit": 1, "used": 0, "forecast": 1}
    actual, first_own, second_own = first["entries"]
    assert actual["draft_id"] == published
    assert actual["timing"] == "started" and actual["started_at"] == "2026-03-29T20:15:00Z"
    assert [
        row["publication_url"] for row in actual["destinations"] if row["state"] == "published"
    ] == [public_url]
    assert first_own["draft_id"] == own and first_own["timing"] == "scheduled"
    assert second_own["draft_id"] == own_other and second_own["timing"] == "scheduled"
    assert {row["platform"] for row in second_own["destinations"]} == {other["name"]}
    assert {row["language"]: row["title"] for row in first_own["destinations"]} == {
        "ru": "Заголовок",
        "en": "Headline en",
        "sr-Latn": "Headline sr-Latn",
    }
    [forecast] = second["entries"]
    assert forecast["draft_id"] == waiting
    assert forecast["timing"] == "forecast"
    assert forecast["scheduled_at"] is None and forecast["started_at"] is None
    [blocked] = plan["unscheduled"]
    assert blocked["draft_id"] == expiring and blocked["blocker"] == "expires_before_slot"

    restarted = create_app(migrated_schema)
    async with (
        restarted.router.lifespan_context(restarted),
        AsyncClient(
            transport=ASGITransport(app=restarted), base_url=str(client.base_url)
        ) as reopened,
    ):
        await login(reopened, "owner", _OWNER_PASSWORD)
        assert (await reopened.get(_PLAN)).json() == plan

        now += timedelta(hours=3)
        next_release = await reopened.post(
            f"/api/v1/distribution/{published}/destinations/{next_destination_id}/manual",
            headers=csrf(reopened),
        )
        assert next_release.status_code == 200, next_release.text
        history = await reopened.get(_PLAN + "?start_date=2026-03-29")
        assert history.status_code == 200, history.text
        historical_first, historical_second, *_ = history.json()["days"]
        assert any(
            row["publication_url"] == public_url
            for row in historical_first["entries"][0]["destinations"]
        )
        assert historical_second["external"]["used"] == 0
        recorded_next = historical_second["entries"][0]
        assert recorded_next["draft_id"] == published and recorded_next["timing"] == "started"
        assert recorded_next["destinations"][0]["destination_id"] == next_destination_id
        assert history.json()["unscheduled"][0]["blocker"] == "expired"

        expired = await reopened.post(
            f"/api/v1/distribution/{expiring}/destinations/{expires_destination}/manual",
            headers=csrf(reopened),
        )
        assert expired.status_code == 409 and "истёк" in expired.json()["detail"]
        started = await reopened.post(
            f"/api/v1/distribution/{waiting}/destinations/{waiting_destination}/manual",
            headers=csrf(reopened),
        )
        assert started.status_code == 200, started.text
        after_restart = await reopened.get(_PLAN)
        assert after_restart.status_code == 200, after_restart.text
        first_day = after_restart.json()["days"][0]
        assert first_day["date"] == second["date"]
        assert first_day["external"] == {"limit": 1, "used": 1, "forecast": 0}
        recorded = next(entry for entry in first_day["entries"] if entry["draft_id"] == waiting)
        assert recorded["timing"] == "started"
        assert {target["platform"] for target in recorded["destinations"]} == {other["name"]}

    draft_url = f"/api/v1/content/{own_other}"
    draft = (await client.get(draft_url)).json()
    changed = await client.patch(
        draft_url,
        headers=csrf(client),
        json={
            "version": draft["version"],
            "language": "ru",
            "title": "Новый заголовок черновика",
            "text": "Новый текст черновика.",
        },
    )
    assert changed.status_code == 200, changed.text
    plan_with_edit = (await client.get(_PLAN + "?start_date=2026-03-29")).json()
    previous_schedule = next(
        entry for entry in plan_with_edit["days"][0]["entries"] if entry["draft_id"] == own_other
    )
    assert previous_schedule["blocker"] is not None
    assert previous_schedule["destinations"] == second_own["destinations"]


async def test_media_plan_keeps_one_destination_when_an_account_is_added_under_a_new_id(
    editorial_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    original = await _register(client, _platform("Первая площадка", "same-account"))
    alias = await _register(client, _platform("Вторая площадка", "same-account"))
    draft_id = await _new_draft(client, "Заметка для общего аккаунта.")
    await _approve_texts(client, database_sessions, draft_id)
    scheduled_at = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    distribution = f"/api/v1/distribution/{draft_id}"

    async def schedule(platform_name: str, selection_version: int) -> dict[str, str]:
        preview = await _choose(client, draft_id, selection_version, [platform_name])
        approval = await _confirm(client, draft_id, preview["preview_token"])
        result = await client.put(
            f"{distribution}/schedule",
            headers=csrf(client),
            json={"approval_id": approval["id"], "scheduled_at": scheduled_at},
        )
        assert result.status_code == 200, result.text
        return next(
            target for target in result.json()["destinations"] if target["language"] == "ru"
        )

    first = await schedule(original["name"], 0)
    first_manual = f"{distribution}/destinations/{first['destination_id']}/manual"
    release = await client.post(first_manual, headers=csrf(client))
    assert release.status_code == 200, release.text
    published_url = "https://same-account.test/posts/first"
    finished = await client.put(
        first_manual,
        headers=csrf(client),
        json={
            "attempt_id": release.json()["attempt_id"],
            "outcome": "published",
            "publication_url": published_url,
        },
    )
    assert finished.status_code == 200, finished.text

    second = await schedule(alias["name"], 1)
    assert first["destination_id"] != second["destination_id"]
    assert first["url"] == second["url"]
    denied = await client.post(
        f"{distribution}/destinations/{second['destination_id']}/manual", headers=csrf(client)
    )
    assert denied.status_code == 409
    assert "уже начат или подтверждён" in denied.json()["detail"]

    result = await client.get(_PLAN)
    assert result.status_code == 200, result.text
    [shown] = [
        target
        for day in result.json()["days"]
        for entry in day["entries"]
        if entry["draft_id"] == draft_id
        for target in entry["destinations"]
        if target["url"] == first["url"]
    ]
    assert shown["destination_id"] == first["destination_id"]
    assert shown["state"] == "published" and shown["publication_url"] == published_url


@pytest.mark.parametrize("overdue", [False, True], ids=["future", "overdue"])
async def test_media_plan_places_new_destinations_on_the_new_schedule_after_restart(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
    overdue: bool,
) -> None:
    first_release_time = datetime(2026, 12, 4, 9, tzinfo=UTC)
    now = first_release_time
    planned_time = first_release_time + timedelta(days=-1 if overdue else 1)

    def fixed_clock() -> datetime:
        return now

    for module in (service, review, approval, manual_release, media_plan):
        monkeypatch.setattr(module, "utc_now", fixed_clock)

    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    original = await _register(client, _platform("Первая площадка", "original"))
    alternate = await _register(client, _platform("Вторая площадка", "alternate"))
    first_draft = await _new_draft(client, "Пост для двух отдельных выпусков.")
    second_draft = await _new_draft(client, "Второй собственный пост.")
    for draft_id in (first_draft, second_draft):
        await _approve_texts(client, database_sessions, draft_id)

    async def schedule(draft_id: str, platform: str, version: int, at: datetime) -> str:
        preview = await _choose(client, draft_id, version, [platform])
        confirmed = await _confirm(client, draft_id, preview["preview_token"])
        distribution = f"/api/v1/distribution/{draft_id}"
        result = await client.put(
            f"{distribution}/schedule",
            headers=csrf(client),
            json={"approval_id": confirmed["id"], "scheduled_at": at.isoformat()},
        )
        assert result.status_code == 200, result.text
        target = next(
            target
            for target in result.json()["destinations"]
            if target["language"] == "ru" and target["platform"] == platform
        )
        return f"{distribution}/destinations/{target['destination_id']}/manual"

    original_path = await schedule(first_draft, original["name"], 0, now)
    release = await client.post(original_path, headers=csrf(client))
    assert release.status_code == 200, release.text
    public_url = "https://original.test/posts/one"
    confirmed = await client.put(
        original_path,
        headers=csrf(client),
        json={
            "attempt_id": release.json()["attempt_id"],
            "outcome": "published",
            "publication_url": public_url,
        },
    )
    assert confirmed.status_code == 200, confirmed.text

    alternate_path = await schedule(first_draft, alternate["name"], 1, planned_time)
    second_path = await schedule(second_draft, original["name"], 0, planned_time)
    if not overdue:
        before_due = await client.post(alternate_path, headers=csrf(client))
        assert before_due.status_code == 409, before_due.text

    restarted = create_app(migrated_schema)
    async with (
        restarted.router.lifespan_context(restarted),
        AsyncClient(
            transport=ASGITransport(app=restarted), base_url=str(client.base_url)
        ) as reopened,
    ):
        await login(reopened, "owner", _OWNER_PASSWORD)
        plan_url = f"{_PLAN}?start_date=2026-12-03"
        response = await reopened.get(plan_url)
        assert response.status_code == 200, response.text
        days = {day["date"]: day["entries"] for day in response.json()["days"]}
        [historic] = days["2026-12-04"]
        assert historic["draft_id"] == first_draft and historic["timing"] == "started"
        assert [
            (target["platform"], target["state"], target["publication_url"])
            for target in historic["destinations"]
        ] == [(original["name"], "published", public_url)]
        assert historic["destinations"][0]["title"] == "Заголовок"
        scheduled = {entry["draft_id"]: entry for entry in days[planned_time.date().isoformat()]}
        assert set(scheduled) == {first_draft, second_draft}
        for draft_id, platform in ((first_draft, alternate), (second_draft, original)):
            entry = scheduled[draft_id]
            assert entry["timing"] == "scheduled"
            assert entry["scheduled_at"] == planned_time.isoformat().replace("+00:00", "Z")
            assert entry["started_at"] is None
            assert {target["platform"] for target in entry["destinations"]} == {platform["name"]}

        now = first_release_time + timedelta(days=1, hours=2)
        for path in (alternate_path, second_path):
            started = await reopened.post(path, headers=csrf(reopened))
            assert started.status_code == 200, started.text
        days = {
            day["date"]: day["entries"] for day in (await reopened.get(plan_url)).json()["days"]
        }
        assert days["2026-12-04"] == [historic]
        released = days["2026-12-05"]
        assert len(released) == 2
        assert {entry["draft_id"] for entry in released} == {first_draft, second_draft}
        assert {entry["timing"] for entry in released} == {"started"}
        for entry in released:
            platform = alternate if entry["draft_id"] == first_draft else original
            assert {target["platform"] for target in entry["destinations"]} == {platform["name"]}
            assert {target["state"] for target in entry["destinations"]} == {"started", "pending"}


async def test_media_plan_uses_postgresql_midnight_in_a_repeated_hour(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = editorial_client
    now = datetime(2026, 10, 25, 0, 20, tzinfo=UTC)

    def fixed_clock() -> datetime:
        return now

    for module in (service, review, approval, external_quota, manual_release, media_plan):
        monkeypatch.setattr(module, "utc_now", fixed_clock)

    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))
    quota_path = "/api/v1/distribution/external-quota"
    quota = await client.put(
        quota_path, headers=csrf(client), json={"daily_limit": 2, "timezone": "Atlantic/Azores"}
    )
    assert quota.status_code == 200, quota.text

    async def external(label: str, published_at: datetime) -> tuple[str, str]:
        created = await client.post(
            "/api/v1/content/external",
            headers=csrf(client),
            json={
                "language": "ru",
                "material_language": "en",
                "text": f"Разбор материала {label}.",
                "url": f"https://original.example/{label}",
                "published_at": published_at.isoformat(),
            },
        )
        assert created.status_code == 201, created.text
        draft_id = created.json()["id"]
        await _approve_texts(client, database_sessions, draft_id)
        preview = await _choose(client, draft_id, 0, [platform["name"]])
        approved = await _confirm(client, draft_id, preview["preview_token"])
        base = f"/api/v1/distribution/{draft_id}"
        scheduled = await client.put(
            f"{base}/schedule", headers=csrf(client), json={"approval_id": approved["id"]}
        )
        assert scheduled.status_code == 200, scheduled.text
        destination_id = scheduled.json()["destinations"][0]["destination_id"]
        return str(draft_id), f"{base}/destinations/{destination_id}/manual"

    recorded, release_path = await external("recorded", now - timedelta(days=1))
    result = await client.post(release_path, headers=csrf(client))
    assert result.status_code == 200, result.text
    expires, _ = await external("expires", now - timedelta(days=14) + timedelta(minutes=20))
    fresh, fresh_path = await external("fresh", now - timedelta(hours=2))

    path = _PLAN + "?start_date=2026-10-24"
    response = await client.get(path)
    assert response.status_code == 200, response.text
    previous_day, current_day, next_day, *_ = response.json()["days"]
    assert previous_day["external"] == {"limit": 2, "used": 0, "forecast": 0}
    assert previous_day["entries"] == []
    assert current_day["external"] == {"limit": 2, "used": 1, "forecast": 1}
    recorded_entry, expiring_entry = current_day["entries"]
    assert recorded_entry["draft_id"] == recorded
    assert recorded_entry["started_at"] == "2026-10-25T00:20:00Z"
    assert expiring_entry["draft_id"] == expires and expiring_entry["timing"] == "forecast"
    [later_forecast] = next_day["entries"]
    assert later_forecast["draft_id"] == fresh and later_forecast["timing"] == "forecast"
    assert response.json()["unscheduled"] == []
    assert (await client.get(quota_path)).json()["used"] == current_day["external"]["used"]

    now = datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    started = await client.post(fresh_path, headers=csrf(client))
    assert started.status_code == 200, started.text
    after_release = (await client.get(path)).json()
    _, current_day, *_ = after_release["days"]
    assert current_day["external"] == {"limit": 2, "used": 2, "forecast": 0}
    assert [item["started_at"] for item in current_day["entries"]] == [
        "2026-10-25T00:20:00Z",
        "2026-10-25T01:00:00Z",
    ]
    [expired] = after_release["unscheduled"]
    assert expired["draft_id"] == expires and expired["blocker"] == "expired"
    assert (await client.get(quota_path)).json()["used"] == current_day["external"]["used"]
