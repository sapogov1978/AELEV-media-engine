from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from test_development_news import _EFFECT, _event, _source
from test_development_release import (
    _dispatch_due_publications,
    _draft_news,
    _schedule_news,
)
from test_development_release import (
    development_publication as development_publication,
)
from test_publication_targets import (
    PublicationFixturePublisher,
    Sessions,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_security_api import csrf
from test_web_own_release import _editor_page, pw

from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import automatic_worker, media_plan
from aelev_media_engine.sources.schemas import SourceDraft, SourceImportBatch, SourceKind
from aelev_media_engine.sources.service import (
    SOURCE_REVISION_KIND,
    import_source_batch,
    prepare_source_revision,
    register_source,
)
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres


async def _news(client: AsyncClient, sessions: Sessions, index: int) -> tuple[str, list[UUID]]:
    editor = await editor_principal(client, sessions)
    async with sessions.begin() as session:
        source = await _source(session, editor, index)
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=tuple(
                    _event(source, _EFFECT, days_ago=i, name=f"event-{i}") for i in (3, 2, 1)
                ),
                advance_cursor=True,
                next_cursor="done",
                initial_complete=True,
            ),
        )
    await run_batch(sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    return f"/api/v1/sources/internal/{source.id}", [r.revision_id for r in batch.records]


async def test_confirmed_removal_in_browser_covers_archived_and_skips_other_source(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
) -> None:
    client, _ = development_publication
    path, revisions = await _news(client, database_sessions, 0)
    other, other_revisions = await _news(client, database_sessions, 1)
    draft = await _draft_news(client, revisions[0])
    keep = await _draft_news(client, other_revisions[0])
    token = (await client.get(path + "/removal")).json()["confirmation"]
    archived = await _draft_news(client, revisions[1])
    async with database_sessions.begin() as session:
        (await session.get_one(Draft, UUID(archived))).archived_at = utc_now()
    assert (
        await client.delete(path, headers=csrf(client), params={"confirmation": token})
    ).status_code == 409
    assert (await client.get(path)).status_code == 200
    async with _editor_page(client) as page:
        await page.goto(str(client.base_url.join("/manage/internal-sources")))
        card = (
            page.locator("details")
            .filter(has=page.locator("summary.source-summary", has_text="AELEV Repo 0"))
            .last
        )
        await card.locator("summary.source-summary").click()
        remove = card.get_by_role("button", name="Удалить", exact=True)
        messages = []

        async def dismiss(dialog: Any) -> None:
            messages.append(dialog.message)
            await dialog.dismiss()

        page.once("dialog", dismiss)
        await remove.click()
        await pw.expect(remove).to_be_enabled()
        assert "Постов к удалению — 2" in messages[0] and "в архиве — 1" in messages[0]
        for draft_id in (draft, archived):
            assert (await client.get("/api/v1/content/" + draft_id)).status_code == 200
        page.once("dialog", lambda dialog: dialog.accept())
        async with page.expect_response(
            lambda response: response.request.method == "DELETE"
        ) as deleting:
            await remove.click()
        assert (await deleting.value).status == 204
        await pw.expect(page.locator("summary.source-summary")).to_have_count(1)
    assert (await client.get(path)).status_code == 404
    assert (await client.get(other)).status_code == 200
    assert (await client.get("/api/v1/content/" + keep)).status_code == 200
    for draft_id in (draft, archived):
        assert (await client.get("/api/v1/content/" + draft_id)).status_code == 404
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        await register_source(
            session,
            SourceDraft(
                kind=SourceKind.DEVELOPMENT,
                adapter="github",
                url="https://github.com/aelev/repo-0/blob/main/CHANGELOG.md",
                display_name="AELEV Repo 0",
                external_id="100",
            ),
            principal=editor,
            restore_archived=True,
        )
        source = await _source(session, editor, 0)
        await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(),
                advance_cursor=True,
                next_cursor="done",
                initial_complete=True,
            ),
        )
    assert (await client.get(path + "/diagnostics")).json()["revisions"] == 0
    queue = (await client.get("/api/v1/content/development")).json()
    assert {row["source_revision_id"] for row in queue["items"]} == {
        str(i) for i in other_revisions
    }
    assert (
        await client.delete(path, headers=csrf(client), params={"confirmation": token})
    ).status_code == 409


async def test_source_removal_preserves_confirmed_release_and_stops_pending(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, publisher = development_publication
    platform = await _register(client, _platform("Канал редакции", "removal"))
    await _qualify_fixture_routes(database_sessions, platform)
    path, revisions = await _news(client, database_sessions, 0)
    released = await _schedule_news(client, database_sessions, revisions[0], platform["name"])
    pending = await _schedule_news(client, database_sessions, revisions[1], platform["name"])
    before = (await client.get(path + "/removal")).json()
    assert before["scheduled"] == before["unpublished"] == 2
    now = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 3
    inflight = (await client.get(path + "/removal")).json()
    assert inflight["unconfirmed"] == 1
    for preview in (before, inflight):
        result = await client.delete(
            path, headers=csrf(client), params={"confirmation": preview["confirmation"]}
        )
        assert result.status_code == 409
    now += timedelta(minutes=1)
    await _dispatch_due_publications(database_sessions, publisher, now)
    history = (await client.get(released)).json()
    assert len(history) == 3 and all(row["attempt_state"] == "published" for row in history)
    confirmed = (await client.get(path + "/removal")).json()
    assert confirmed["scheduled"] == confirmed["unpublished"] == confirmed["published"] == 1
    params = {"confirmation": confirmed["confirmation"]}
    assert (await client.delete(path, params=params)).status_code == 403
    async with database_sessions.begin() as session:
        await session.scalar(
            select(Draft).where(Draft.source_revision_id == revisions[1]).with_for_update()
        )
        assert (await client.delete(path, headers=csrf(client), params=params)).status_code == 409
    response = await client.delete(path, headers=csrf(client), params=params)
    assert response.status_code == 204, response.text
    assert (await client.get(released)).json() == history
    for approved in (True, False):
        listing = await client.get(
            "/api/v1/content",
            params={
                "source_group": "internal",
                "release_approved": approved,
                "include_total": True,
            },
        )
        assert listing.headers["X-Total-Count"] == "0"
        assert listing.json() == []
    assert (await client.get(pending)).status_code == 404
    assert len((await client.get("/api/v1/distribution/schedules")).json()) == 1
    plan = await client.get("/api/v1/content/media-plan", params={"platform_id": platform["id"]})
    assert plan.status_code == 200 and str(revisions[1]) not in plan.text
    now += timedelta(days=1)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 3
    added = await _register(client, _platform("Новый канал", "added"))
    await _qualify_fixture_routes(database_sessions, added)
    plan = await client.get("/api/v1/content/media-plan", params={"platform_id": added["id"]})
    assert plan.status_code == 200 and str(revisions[0]) not in plan.text
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 3
    assert (await client.get(released)).json() == history


async def test_partial_release_keeps_one_publication_and_cancels_two_languages(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import update

    from aelev_media_engine.job_models import Job
    from aelev_media_engine.publication.automatic_worker import AUTOMATIC_DELIVERY_KIND

    client, publisher = development_publication
    platform = await _register(client, _platform("Языковые каналы", "partial"))
    await _qualify_fixture_routes(database_sessions, platform)
    path, revisions = await _news(client, database_sessions, 0)
    routes = await _schedule_news(client, database_sessions, revisions[0], platform["name"])
    now = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    await _dispatch_due_publications(database_sessions, publisher, now, max_jobs=1)
    assert len(publisher.sent) == 1
    async with database_sessions.begin() as session:
        await session.execute(
            update(Job)
            .where(Job.kind == AUTOMATIC_DELIVERY_KIND, Job.attempts == 0)
            .values(available_at=now + timedelta(hours=1))
        )
    now += timedelta(minutes=1)
    await _dispatch_due_publications(database_sessions, publisher, now, max_jobs=1)
    summary = (await client.get(path + "/removal")).json()
    assert summary["published"] == 1 and summary["unconfirmed"] == 0
    assert summary["unpublished"] == 0
    before = (await client.get(routes)).json()
    assert len(before) == 2
    result = await client.delete(
        path, headers=csrf(client), params={"confirmation": summary["confirmation"]}
    )
    assert result.status_code == 204, result.text
    now += timedelta(hours=3)
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 1
    assert (await client.get("/api/v1/content?source_group=internal")).json() == []
    history = (await client.get(routes)).json()
    assert {row["intent_id"] for row in history} == {row["intent_id"] for row in before}
    schedule = await client.get(routes.removesuffix("automatic") + "schedule")
    assert schedule.status_code == 200, schedule.text
    assert schedule.json()["source_removed"]
    assert {target["destination_id"] for target in schedule.json()["automatic_targets"]} <= {
        row["destination_id"] for row in history
    }
    assert (
        sum(
            entry["attempt_state"] == "published" and not entry["cancelled_at"] for entry in history
        )
        == 1
    )
    assert sum(bool(entry["cancelled_at"]) for entry in history) == 1


@pytest.mark.parametrize("complete", [True, False])
async def test_removed_channel_hides_only_fully_published_telegram_links(
    complete: bool,
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_editorial_images import ImageStorageFixture, _png
    from test_publication_media_plan import _deliver, _plan, _schedule, _set_clock
    from test_publication_targets import _approve_texts

    from aelev_media_engine.editorial.images import attach_image

    client, publisher = development_publication
    now = (utc_now() - timedelta(days=2)).replace(hour=12, minute=0)
    _set_clock(monkeypatch, lambda: now)
    platform = await _register(client, _platform("Приёмка", "oneoff"))
    await _qualify_fixture_routes(database_sessions, platform)
    content = "/api/v1/content"

    async def add(number: int) -> str:
        result = await client.post(
            content + "/external",
            headers=csrf(client),
            json={
                "language": "ru",
                "material_language": "en",
                "text": f"Отдельный материал {number}.",
                "url": f"https://t.me/market_news/{number}",
                "published_at": (now - timedelta(hours=2)).isoformat(),
            },
        )
        assert result.status_code == 201, result.text
        return str(result.json()["id"])

    async def listing() -> list[str]:
        response = await client.get(
            content,
            params={"source_group": "external", "release_approved": False, "include_total": True},
        )
        assert response.status_code == 200, response.text
        ids = [item["id"] for item in response.json()]
        assert int(response.headers["X-Total-Count"]) == len(ids)
        return ids

    sent = await add(215)
    await _approve_texts(client, database_sessions, sent)
    await _schedule(client, sent, platform)
    plan = (await client.get(_plan(platform))).json()
    [entry] = [row for day in plan["days"] for row in day["entries"] if row["draft_id"] == sent]
    now = datetime.fromisoformat(entry["scheduled_at"])
    await _deliver(database_sessions, publisher, lambda: now)
    now += timedelta(minutes=1)
    await _deliver(database_sessions, publisher, lambda: now, max_jobs=20 if complete else 1)
    feed = (await client.get(content + "/feed")).json()["posts"]
    assert len(feed) == (3 if complete else 1)
    principal = await editor_principal(client, database_sessions)

    async def replace_image(color: str) -> None:
        async with database_sessions.begin() as session:
            draft = await session.get_one(Draft, UUID(sent))
            await attach_image(
                session,
                ImageStorageFixture(),
                draft,
                version=draft.version,
                actor_id=principal.actor_id,
                content=_png(color),
                media_type="image/png",
            )

    await replace_image("blue")
    now += timedelta(minutes=1)
    waiting = await add(216)

    async def remove_channel(username: str) -> None:
        async with database_sessions.begin() as session:
            source = await register_source(
                session,
                SourceDraft(
                    adapter="telegram",
                    external_id="@" + username,
                    display_name=username,
                    url="https://t.me/" + username,
                ),
                principal=principal,
            )
        path = f"/api/v1/sources/external/{source.id}"
        preview = (await client.get(path + "/removal")).json()
        assert preview["unpublished"] == preview["published"] == 0
        response = await client.delete(
            path, headers=csrf(client), params={"confirmation": preview["confirmation"]}
        )
        assert response.status_code == 204, response.text

    await remove_channel("marketxnews")
    assert set(await listing()) == {sent, waiting}
    await remove_channel("market_news")
    assert set(await listing()) == ({waiting} if complete else {sent, waiting})
    assert (await client.get(content + "/feed")).json()["posts"] == feed
    assert (await client.get(content + "/" + sent)).status_code == 200
    assert (await client.get(content + "/inbox?kind=external")).json() == []
    await replace_image("red")
    assert set(await listing()) == {sent, waiting}
