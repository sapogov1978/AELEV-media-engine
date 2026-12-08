from datetime import timedelta
from functools import partial
from uuid import UUID, uuid4

import pytest
from conftest import accept_screened_candidate, editor_principal, run_cli
from httpx import AsyncClient
from sqlalchemy import func, select
from test_development_release import _dispatch_due_publications
from test_editorial_selection import _PERMISSIONS, _event, _observe
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _choose,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_publication_targets import publication_client as publication_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.analytics.collection import InvalidMetricObservation, collect_snapshot
from aelev_media_engine.analytics.contracts import (
    LinkObservation,
    Metric,
    ProviderSnapshot,
    PublicationProof,
    Reading,
)
from aelev_media_engine.analytics.history import PublicationNotVerified, _confirmed_topic
from aelev_media_engine.analytics.jobs import (
    METRICS_COLLECTION_KIND,
    build_metrics_handler,
    enqueue_due_metrics,
)
from aelev_media_engine.analytics.models import AnalyticsPublication, MetricSnapshot
from aelev_media_engine.config import Settings
from aelev_media_engine.editorial.models import Draft
from aelev_media_engine.editorial.selection_models import (
    EditorialCandidateDecision,
    EditorialSelection,
)
from aelev_media_engine.job_handlers import build_job_handlers
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication.automatic_models import AutomaticDeliveryAttempt
from aelev_media_engine.sources.models import Source
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres
_ARTICLE = "https://article.example/research"


@pytest.fixture
async def confirmed_attempt(publication_client: AsyncClient, database_sessions: Sessions) -> UUID:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    data = _platform("Архивное имя площадки", "editorial")
    for item in data["destinations"]:
        item["enabled"] = item["language"] == "ru"
    platform = await _register(client, data)
    await _qualify_fixture_routes(database_sessions, platform)
    response = await client.post(
        "/api/v1/content/external",
        headers=csrf(client),
        json={
            "url": "https://announcements.example/research",
            "article_url": _ARTICLE,
            "material_language": "ru",
            "language": "ru",
            "text": "В статье исследуют рыночный сигнал.",
            "published_at": (utc_now() - timedelta(days=1)).isoformat(),
        },
    )
    assert response.status_code == 201, response.text
    draft = response.json()
    tagged = await client.put(
        f"/api/v1/content/{draft['id']}/tags",
        headers=csrf(client),
        json={"version": draft["version"], "tags": ["#SignalDetection", "#Research"]},
    )
    assert tagged.status_code == 200, tagged.text
    await _approve_texts(client, database_sessions, draft["id"])
    selection = await _choose(client, draft["id"], 0, [platform["name"]])
    released = await client.post(
        f"/api/v1/approvals/{draft['id']}",
        headers=csrf(client),
        json={"expected_preview_token": selection["preview_token"], "publish_now": True},
    )
    assert released.status_code == 200, released.text
    publisher = PublicationFixturePublisher()
    now = utc_now()
    async with database_sessions() as session:
        [attempt] = (await session.scalars(select(AutomaticDeliveryAttempt))).all()
        assert attempt.state == "accepted"
        attempt_id = attempt.id
    with pytest.raises(PublicationNotVerified):
        await collect_snapshot(database_sessions, attempt_id, uuid4(), {})
    await _dispatch_due_publications(database_sessions, publisher, now + timedelta(minutes=1))
    return attempt_id


class _Provider:
    def __init__(self, click_url: str | None = _ARTICLE, *, mismatched: bool = False) -> None:
        self.click_url = click_url
        self.mismatched = mismatched
        self.calls: list[PublicationProof] = []

    async def read_metrics(self, published: PublicationProof) -> ProviderSnapshot:
        self.calls.append(published)
        return ProviderSnapshot(
            provider_reference=published.provider_reference if not self.mismatched else "foreign",
            provider_post_id=published.provider_post_id,
            destination_url=published.destination_url,
            measured_at=utc_now(),
            source="fixture.insights",
            schema_version=2,
            metrics={
                Metric.IMPRESSIONS: Reading(value=100, basis="fixture.post"),
                Metric.REACTIONS: Reading(value=0, basis="fixture.post"),
                Metric.CLICKS: Reading(value=50, basis="fixture.post"),
            },
            link_clicks=(
                LinkObservation(url=self.click_url, value=3, basis="fixture.post")
                if self.click_url is not None
                else None
            ),
        )


async def test_collection_keeps_verified_release_zero_and_missing_metrics(
    confirmed_attempt: UUID, database_sessions: Sessions, migrated_schema: Settings
) -> None:
    provider = _Provider()
    providers = {PUBLICATION_FIXTURE_KEY: provider}
    collection_id = uuid4()
    snapshot = await collect_snapshot(
        database_sessions, confirmed_attempt, collection_id, providers
    )
    repeated = await collect_snapshot(
        database_sessions, confirmed_attempt, collection_id, providers
    )
    assert snapshot.collection_id == repeated.collection_id == collection_id
    assert repeated.metrics == snapshot.metrics
    assert len(provider.calls) == 1
    assert snapshot.source == "fixture.insights" and snapshot.schema_version == 2
    assert snapshot.metrics[Metric.IMPRESSIONS]["value"] == 100
    assert snapshot.metrics[Metric.REACTIONS]["value"] == 0
    assert snapshot.metrics[Metric.REACTIONS]["reason"] is None
    assert snapshot.metrics[Metric.COMMENTS]["value"] is None
    assert snapshot.metrics[Metric.COMMENTS]["reason"] == "not_reported"
    assert snapshot.metrics[Metric.CLICKS]["value"] == 3
    assert snapshot.click_url == _ARTICLE
    async with database_sessions() as session:
        publication = await session.get_one(AnalyticsPublication, confirmed_attempt)
        assert publication.source_url == _ARTICLE and publication.topic is None
        assert publication.platform_name == "Архивное имя площадки" and publication.language == "ru"
        assert set(publication.tags) == {"#SignalDetection", "#Research"}
        assert publication.confirmed_at <= snapshot.measured_at <= snapshot.collected_at
        assert await session.scalar(select(func.count()).select_from(MetricSnapshot)) == 1
    with pytest.raises(AssertionError, match="Откат удалит сохранённую историю публикаций"):
        run_cli(migrated_schema, "alembic", "downgrade", "0037_editorial_bot_delivery")


async def test_collection_refuses_foreign_proof_and_does_not_attribute_another_link(
    confirmed_attempt: UUID, database_sessions: Sessions
) -> None:
    wrong = {PUBLICATION_FIXTURE_KEY: _Provider(mismatched=True)}
    with pytest.raises(InvalidMetricObservation):
        await collect_snapshot(database_sessions, confirmed_attempt, uuid4(), wrong)
    other_link = {PUBLICATION_FIXTURE_KEY: _Provider(click_url=f"{_ARTICLE}?other=publication")}
    snapshot = await collect_snapshot(database_sessions, confirmed_attempt, uuid4(), other_link)
    assert snapshot.click_url is None
    assert snapshot.metrics[Metric.CLICKS]["value"] is None
    assert snapshot.metrics[Metric.CLICKS]["reason"] == "unverified_link"
    assert snapshot.metrics[Metric.IMPRESSIONS]["value"] == 100


async def test_collection_cannot_attribute_general_post_clicks(
    confirmed_attempt: UUID, database_sessions: Sessions
) -> None:
    providers = {PUBLICATION_FIXTURE_KEY: _Provider(click_url=None)}
    snapshot = await collect_snapshot(database_sessions, confirmed_attempt, uuid4(), providers)
    assert snapshot.metrics[Metric.CLICKS]["value"] is None
    assert snapshot.metrics[Metric.CLICKS]["reason"] == "unverified_link"
    assert snapshot.click_url is None


async def test_scheduled_collection_records_unsupported_once(
    confirmed_attempt: UUID, database_sessions: Sessions
) -> None:
    schedule = partial(enqueue_due_metrics, providers={})
    handlers = {METRICS_COLLECTION_KIND: build_metrics_handler({})}
    first = await run_batch(database_sessions, handlers, schedule_due=schedule)
    retry = await run_batch(database_sessions, handlers, schedule_due=schedule)
    assert first.succeeded == 1 and retry.claimed == 0
    async with database_sessions() as session:
        [snapshot] = (await session.scalars(select(MetricSnapshot))).all()
        assert snapshot.attempt_id == confirmed_attempt
        assert snapshot.metrics[Metric.CLICKS]["reason"] == "unsupported"
        assert all(
            reading["value"] is None and reading["reason"] == "unsupported"
            for reading in snapshot.metrics.values()
        )


async def test_confirmed_topic_comes_from_the_decision_at_draft_creation(
    publication_client: AsyncClient, database_sessions: Sessions
) -> None:
    client = publication_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    editor = await editor_principal(client, database_sessions)
    async with database_sessions.begin() as session:
        source_id, [revision] = await _observe(
            session, editor, "ready", (_event("ready"),), permissions=_PERMISSIONS
        )
        source = await session.get_one(Source, source_id)
        policy = source.policy_version
    await run_batch(database_sessions, build_job_handlers(None))
    revision_id = UUID(revision)
    await accept_screened_candidate(client, database_sessions, revision_id, policy)
    response = await client.post(
        "/api/v1/content/from-source",
        headers=csrf(client),
        json={
            "source_revision_id": revision,
            "material_language": "ru",
            "language": "ru",
            "text": "Проверяем подтверждённую тему.",
        },
    )
    assert response.status_code == 201, response.text
    draft_id = UUID(response.json()["id"])
    async with database_sessions.begin() as session:
        draft = await session.get_one(Draft, draft_id)
        topic = await _confirmed_topic(session, draft)
        assert topic is not None
        later = draft.created_at + timedelta(seconds=1)
        session.add(
            EditorialSelection(
                revision_id=revision_id,
                policy_version=policy + 1,
                topic="Другая тема",
                reason="Новое решение редактора",
                created_at=later,
            )
        )
        await session.flush()
        session.add(
            EditorialCandidateDecision(
                revision_id=revision_id,
                policy_version=policy + 1,
                decision="accepted",
                editor_id=editor.actor_id,
                decided_at=later,
            )
        )
        await session.flush()
        assert await _confirmed_topic(session, draft) == topic
