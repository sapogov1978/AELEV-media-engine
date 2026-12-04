import asyncio
from datetime import datetime, timedelta

import pytest
from conftest import run_cli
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
from aelev_media_engine.editorial import queues, review, service
from aelev_media_engine.publication import approval, external_quota, manual_release

pytestmark = pytest.mark.postgres
_QUOTA = "/api/v1/distribution/external-quota"
_DISTRIBUTION = "/api/v1/distribution"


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
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    migrated_schema: Settings,
    monkeypatch: pytest.MonkeyPatch,
    timezone: str,
    reset_at: str,
    next_reset_at: str,
) -> None:
    client = editorial_client
    now = datetime.fromisoformat(reset_at) - timedelta(minutes=1)

    def current_time() -> datetime:
        return now

    for module in (service, review, queues, approval, external_quota, manual_release):
        monkeypatch.setattr(module, "utc_now", current_time)
    assert (await client.get(_QUOTA)).status_code == 401
    queue_url = "/api/v1/content/external"
    assert (await client.get(queue_url)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    author = await _author(client, "quota-author")
    assert (await client.get(_QUOTA, headers=author)).status_code == 403
    assert (await client.get(queue_url, headers=author)).status_code == 403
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
    changed = await client.put(
        _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": 1}
    )
    assert changed.status_code == 200, changed.text
    with pytest.raises(AssertionError, match="Нельзя удалить действующие настройки"):
        run_cli(migrated_schema, "alembic", "downgrade", "0022_manual_publication")
    configured = await client.put(_QUOTA, headers=csrf(client), json=initial_quota)
    assert configured.status_code == 200, configured.text
    assert configured.json() == {**initial_quota, "used": 0, "resets_at": reset_at}
    platform = await _register(client, _platform("Редакционная площадка", "editorial"))

    async def prepare(
        name: str, published_at: datetime | None, *, own: bool = False
    ) -> tuple[str, dict[str, str]]:
        if own:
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
        if own:
            data["scheduled_at"] = now.isoformat()
        scheduled = await client.put(f"{path}/schedule", headers=csrf(client), json=data)
        if published_at is None and not own:
            assert scheduled.status_code == 409
        else:
            assert scheduled.status_code == 200, scheduled.text
        if published_at is not None:
            assert datetime.fromisoformat(
                scheduled.json()["expires_at"]
            ) == published_at + timedelta(days=14)
            assert scheduled.json()["scheduled_at"] is None
        return path, {
            item["language"]: f"{path}/destinations/{item['destination_id']}/manual"
            for item in preview["targets"]
        }

    await prepare("undated", None)
    origin = now - timedelta(days=1)
    candidates = [(await prepare(name, origin))[1] for name in ("first", "second", "third")]
    _, fourth = await prepare("fourth", origin)
    _, next_day = await prepare("next-day", origin)
    _, delayed = await prepare("delayed", origin)
    expiring_at = now + timedelta(seconds=30)
    _, expiring = await prepare("expiring", expiring_at - timedelta(days=14))
    _, own_urls = await prepare("own", None, own=True)
    own_after_restart = [
        (await prepare(name, None, own=True))[1] for name in ("own-first", "own-second")
    ]
    assert (await client.get(_QUOTA)).json()["used"] == 0
    results = await asyncio.gather(
        *(client.post(candidate["en"], headers=csrf(client)) for candidate in candidates)
    )
    assert sorted(result.status_code for result in results) == [200, 200, 409]
    rejected = next(i for i, result in enumerate(results) if result.status_code == 409)
    accepted = next(i for i, result in enumerate(results) if result.status_code == 200)
    assert (await client.get(_QUOTA)).json()["used"] == 2
    duplicate = await client.post(candidates[accepted]["en"], headers=csrf(client))
    assert duplicate.json() == results[accepted].json()

    stopped = await client.put(
        _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": 0}
    )
    assert stopped.status_code == 200 and stopped.json()["daily_limit"] == 0
    assert stopped.json()["used"] == 2
    assert (await client.post(candidates[rejected]["en"], headers=csrf(client))).status_code == 409
    with pytest.raises(AssertionError, match="Предыдущая схема не поддерживает языки"):
        run_cli(migrated_schema, "alembic", "downgrade", "0033_publication_accounts")
    started_url = candidates[accepted]["en"]
    started_id = results[accepted].json()["attempt_id"]
    absence = await client.put(
        started_url,
        headers=csrf(client),
        json={"attempt_id": started_id, "outcome": "not_published"},
    )
    assert absence.status_code == 200 and absence.json()["state"] == "absent"
    retry = await client.post(
        f"{started_url}/retry", headers=csrf(client), json={"attempt_id": started_id}
    )
    assert retry.status_code == 200 and retry.json()["attempt_id"] != started_id
    another_language = await client.post(candidates[accepted]["ru"], headers=csrf(client))
    assert another_language.status_code == 200
    assert another_language.json()["source_attribution"] == "link"
    assert (await client.get(_QUOTA)).json()["used"] == 2
    assert (await client.post(own_urls["en"], headers=csrf(client))).status_code == 200

    increased = await client.put(
        _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": 4}
    )
    assert increased.status_code == 200 and increased.json()["used"] == 2
    assert (await client.post(candidates[rejected]["en"], headers=csrf(client))).status_code == 200
    assert (await client.post(fourth["en"], headers=csrf(client))).status_code == 200
    assert (await client.get(_QUOTA)).json()["used"] == 4
    reduced = await client.put(
        _QUOTA, headers=csrf(client), json={**initial_quota, "daily_limit": 1}
    )
    assert reduced.status_code == 200 and reduced.json()["used"] == 4
    assert (await client.post(next_day["en"], headers=csrf(client))).status_code == 409
    now += timedelta(seconds=30)
    expired = await client.post(expiring["en"], headers=csrf(client))
    assert expired.status_code == 409 and "Срок актуальности" in expired.json()["detail"]
    queue = (await client.get(queue_url)).json()
    assert queue["quota"] == (await client.get(_QUOTA)).json()
    assert queue["candidates"] == []
    state_by_url = {item["url"]: item["state"] for item in queue["items"]}
    assert state_by_url["https://original.test/expiring"] == "expired"
    assert state_by_url["https://original.test/undated"] == "date_unknown"
    assert state_by_url["https://original.test/next-day"] == "reviewed"
    assert state_by_url["https://original.test/fourth"] == "release_started"
    assert "https://original.test/own" not in state_by_url
    now += timedelta(minutes=1)

    restarted_app = create_app(migrated_schema)
    async with (
        restarted_app.router.lifespan_context(restarted_app),
        AsyncClient(
            transport=ASGITransport(app=restarted_app), base_url=str(client.base_url)
        ) as restarted,
    ):
        await login(restarted, "owner", _OWNER_PASSWORD)
        assert (await restarted.get(_QUOTA)).json() == {
            "daily_limit": 1,
            "timezone": timezone,
            "used": 0,
            "resets_at": next_reset_at,
        }
        assert (
            await restarted.post(candidates[accepted]["sr-Latn"], headers=csrf(restarted))
        ).status_code == 200
        assert (await restarted.get(_QUOTA)).json()["used"] == 0
        assert (await restarted.post(next_day["en"], headers=csrf(restarted))).status_code == 200
        blocked = await restarted.post(delayed["en"], headers=csrf(restarted))
        assert blocked.status_code == 409 and "Суточный лимит" in blocked.json()["detail"]
        expired = await restarted.post(expiring["en"], headers=csrf(restarted))
        assert expired.status_code == 409 and "Срок актуальности" in expired.json()["detail"]
        own_results = await asyncio.gather(
            *(restarted.post(urls["en"], headers=csrf(restarted)) for urls in own_after_restart)
        )
        assert [result.status_code for result in own_results] == [200, 200]
        now += timedelta(hours=1)
        assert (await restarted.get(_QUOTA)).json()["used"] == 1
