from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from conftest import finish_daily_backup
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from test_editorial_translation import TranslationFixture, _accept_original, _record_passed
from test_publication_media_plan import _register_platform, _set_clock
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _choose,
    _release_photo,
)
from test_security_api import _BOOTSTRAP_TOKEN, _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine import jobs, worker
from aelev_media_engine.ai.runtime import build_configured_job_handlers
from aelev_media_engine.app import create_app
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial import external_ranking, translation_input
from aelev_media_engine.editorial.external_ranking import ExternalRanking, RankingRequest
from aelev_media_engine.editorial.model_admission import ModelAdmission
from aelev_media_engine.publication import automatic_schedule, external_planning
from aelev_media_engine.publication.publisher_runtime import configure_publication_runtime
from aelev_media_engine.scheduling import schedule_for

pytestmark = pytest.mark.postgres
_CONTENT = "/api/v1/content"
_APPROVALS = "/api/v1/approvals"


class ControlledRanker:
    async def rank_external(
        self, request: RankingRequest, admit: ModelAdmission
    ) -> ExternalRanking | None:
        if not await admit():
            return None
        score = int(request.text.split()[-1])
        return ExternalRanking(
            trend=0,
            importance=score,
            interest=score,
            trend_supported=False,
            reason="Оценка на управляемых данных.",
        )


@pytest.mark.parametrize("finalized_before_expiry", [False, True])
async def test_ranked_external_slots_translate_only_selected_posts_and_share_urgent_quota(
    migrated_schema: Settings,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
    finalized_before_expiry: bool,
) -> None:
    now = datetime(2026, 12, 7, 21, tzinfo=UTC)

    def clock() -> datetime:
        return now

    _set_clock(monkeypatch, clock)
    for module in (
        jobs,
        worker,
        external_ranking,
        external_planning,
        translation_input,
        automatic_schedule,
    ):
        if hasattr(module, "utc_now"):
            monkeypatch.setattr(module, "utc_now", clock)
    monkeypatch.setattr("aelev_media_engine.editorial.model_admission.utc_now", clock)
    monkeypatch.setattr("aelev_media_engine.editorial.translation.utc_now", clock)
    translator = TranslationFixture()
    ranker = ControlledRanker()
    publisher = PublicationFixturePublisher()
    adapters = {PUBLICATION_FIXTURE_KEY: publisher}
    runtime = configure_publication_runtime(
        database_sessions,
        build_configured_job_handlers(
            database_sessions,
            translation_provider=translator,
            external_ranking_provider=ranker,
        ),
        automatic_adapters=adapters,
    )
    await runtime.refresh()
    schedule = schedule_for(runtime.handlers, automatic_adapter_keys=runtime.automatic_adapter_keys)

    async def tick(*, retrying: int = 0) -> None:
        await finish_daily_backup(migrated_schema, now)
        summary = await worker.run_batch(
            database_sessions,
            runtime.handlers,
            clock=clock,
            max_jobs=50,
            schedule_due=schedule,
        )
        assert summary.failed == retrying

    configured = migrated_schema.model_copy(update={"bootstrap_token": SecretStr(_BOOTSTRAP_TOKEN)})
    app = create_app(
        configured,
        translation_provider=translator,
        external_ranking_provider=ranker,
        automatic_adapters=adapters,
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="https://ranked.test") as client,
    ):
        await create_owner(client)
        await login(client, "owner", _OWNER_PASSWORD)
        platform = await _register_platform(client, database_sessions, "Площадка", "ranked")
        configured_quota = await client.put(
            "/api/v1/distribution/external-quota",
            headers=csrf(client),
            json={"daily_limit": 3, "timezone": "Europe/Belgrade"},
        )
        assert configured_quota.status_code == 200, configured_quota.text
        ids = {}
        for score in (2, 4, 6, 8):
            posted = await client.post(
                f"{_CONTENT}/external",
                headers=csrf(client),
                json={
                    "language": "ru",
                    "material_language": "en",
                    "text": f"Разбор материала {score}",
                    "url": f"https://original.test/ranked-{score}",
                    "published_at": (now - timedelta(hours=score)).isoformat(),
                },
            )
            assert posted.status_code == 201, posted.text
            identifier = posted.json()["id"]
            ids[score] = identifier
            await _release_photo(client, database_sessions, identifier)
            await _accept_original(client, database_sessions, f"{_CONTENT}/{identifier}")
            if score == 6:
                draft = (await client.get(f"{_CONTENT}/{identifier}")).json()
                chosen_languages = await client.put(
                    f"{_CONTENT}/{identifier}/release-languages",
                    headers=csrf(client),
                    json={"version": draft["version"], "languages": ["ru", "en"]},
                )
                assert chosen_languages.status_code == 200, chosen_languages.text
            if score == 2:
                await tick()
                preview = (await client.get(f"{_APPROVALS}/{identifier}")).json()
                assert preview["external_plan"]["score"] is None
                assert not translator.requests
            await _choose(client, identifier, 0, [platform["name"]])
        await tick()
        assert not translator.requests and not publisher.sent
        current = (await client.get(f"{_APPROVALS}/{ids[8]}")).json()
        assert current["external_plan"]["score"] == 16
        assert current["external_plan"]["slot_at"] is None

        now += timedelta(hours=2, minutes=20)
        await tick()
        result = (
            await client.get(f"{_CONTENT}/media-plan", params={"platform_id": platform["id"]})
        ).json()
        [today, *_] = result["days"]
        assert today["date"] == "2026-12-08"
        assert [(entry["draft_id"], entry["scheduled_at"]) for entry in today["entries"]] == [
            (ids[8], "2026-12-08T09:00:00Z"),
            (ids[6], "2026-12-08T13:00:00Z"),
            (ids[4], "2026-12-08T17:00:00Z"),
        ]
        assert len(translator.requests) == 5
        assert all(request.text != "Разбор материала 2" for request in translator.requests)
        assert [
            request.target_language.value
            for request in translator.requests
            if request.text == "Разбор материала 6"
        ] == ["en"]

        preview = (await client.get(f"{_APPROVALS}/{ids[2]}")).json()
        urgent = await client.post(
            f"{_APPROVALS}/{ids[2]}/urgent",
            headers=csrf(client),
            json={"expected_preview_token": preview["preview_token"]},
        )
        assert urgent.status_code == 200, urgent.text
        assert urgent.json()["urgent"]
        moved = (await client.get(f"{_APPROVALS}/{ids[4]}")).json()["external_plan"]
        assert moved["slot_at"] is None
        await tick()
        assert len(translator.requests) == 7

        async def approve_translations(identifier: str) -> None:
            api = f"{_CONTENT}/{identifier}"
            draft = (await client.get(api)).json()
            for revision in draft["revisions"]:
                if revision["language"] != draft["language"]:
                    await _record_passed(database_sessions, UUID(identifier), UUID(revision["id"]))
            review = (await client.get(f"{api}/review")).json()
            finalized = await client.post(
                f"{api}/review",
                headers=csrf(client),
                json={
                    "expected_version": review["version"],
                    "expected_review_token": review["review_token"],
                    "decision": "accepted",
                    "include_fact_citations": False,
                },
            )
            assert finalized.status_code == 200, finalized.text
            approved = (await client.get(f"{_APPROVALS}/{identifier}")).json()
            assert approved["approval"]["current"]

        await approve_translations(ids[8])
        await tick()
        assert not publisher.sent
        await approve_translations(ids[2])
        assert len(publisher.sent) == 3
        assert (await client.get("/api/v1/distribution/external-quota")).json()["used"] == 1
        now += timedelta(seconds=31)
        await tick()
        now = datetime(2026, 12, 8, 10, tzinfo=UTC)
        await tick(retrying=3)
        assert len(publisher.sent) == 6
        assert all(
            item.text.startswith(("Разбор материала 8", "Market research", "Istraživanje"))
            for item in publisher.sent[3:]
        )
        assert (await client.get("/api/v1/distribution/external-quota")).json()["used"] == 2
        now += timedelta(seconds=31)
        await tick()
        assert len(publisher.sent) == 6

        now = datetime(2026, 12, 8, 23, 20, tzinfo=UTC)
        await tick()
        next_day = (
            await client.get(f"{_CONTENT}/media-plan", params={"platform_id": platform["id"]})
        ).json()["days"][0]
        assert next_day["date"] == "2026-12-09"
        assert [entry["draft_id"] for entry in next_day["entries"]] == [ids[6], ids[4]]
        assert len(translator.requests) == 7

        if finalized_before_expiry:
            await approve_translations(ids[6])
        now += timedelta(days=14)
        expired = (await client.get(f"{_CONTENT}/expired")).json()
        assert {entry["id"] for entry in expired} == {ids[6], ids[4]}
        item = next(entry for entry in expired if entry["id"] == ids[6])
        restored = await client.post(
            f"{_CONTENT}/{ids[6]}/requeue",
            headers=csrf(client),
            json={"approval_id": item["approval_id"]},
        )
        assert restored.status_code == 204, restored.text
        now += timedelta(days=1)
        await tick()
        next_day = (
            await client.get(f"{_CONTENT}/media-plan", params={"platform_id": platform["id"]})
        ).json()["days"][0]
        assert [entry["draft_id"] for entry in next_day["entries"]] == [ids[6]]
        assert len(translator.requests) == 7
        if finalized_before_expiry:
            approved_posts = await client.get(
                _CONTENT, params={"source_group": "external", "release_approved": "true"}
            )
            assert ids[6] in {entry["id"] for entry in approved_posts.json()}
            now = datetime.fromisoformat(next_day["entries"][0]["scheduled_at"])
            await tick(retrying=2)
            assert len(publisher.sent) == 8
            assert {post.language for post in publisher.sent[6:]} == {"ru", "en"}
