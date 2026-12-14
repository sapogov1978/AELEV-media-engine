from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from test_analytics_collection import _ARTICLE
from test_analytics_collection import confirmed_attempt as confirmed_attempt
from test_publication_targets import Sessions
from test_publication_targets import publication_client as publication_client
from test_security_api import _AUTHOR_PASSWORD, csrf, login

from aelev_media_engine.analytics.collection import collect_snapshot
from aelev_media_engine.analytics.contracts import Metric, Reading, Unavailable
from aelev_media_engine.analytics.models import AnalyticsPublication, MetricSnapshot
from aelev_media_engine.analytics.reports import ReportDimension, ReportPeriod, _group, read_report
from aelev_media_engine.editorial.models import Language
from aelev_media_engine.security.access import Principal
from aelev_media_engine.security.models import Role


def _snapshot(
    now: datetime,
    attempt_id: UUID,
    impression_count: int,
    clicks: int,
    *,
    source: str = "test.insights",
    click_url: str | None = _ARTICLE,
) -> MetricSnapshot:
    return MetricSnapshot(
        attempt_id=attempt_id,
        collection_id=uuid4(),
        collected_at=now,
        measured_at=now,
        source=source,
        schema_version=1,
        click_url=click_url,
        metrics={
            Metric.IMPRESSIONS: Reading(value=impression_count, basis="test.post").model_dump(),
            Metric.CLICKS: Reading(value=clicks, basis="test.post").model_dump(),
            Metric.REACTIONS: Reading(value=0, basis="test.post").model_dump(),
            Metric.COMMENTS: Reading(reason=Unavailable.ACCESS_DENIED).model_dump(),
        },
    )


def test_report_deduplicates_publications_and_separates_sources() -> None:
    post = uuid4()
    now = datetime(2026, 2, 20, tzinfo=UTC)
    ru = AnalyticsPublication(
        attempt_id=uuid4(), draft_id=post, language=Language.RU, source_url=_ARTICLE
    )
    en = AnalyticsPublication(
        attempt_id=uuid4(), draft_id=post, language=Language.EN, source_url=_ARTICLE
    )
    sr = AnalyticsPublication(
        attempt_id=uuid4(), draft_id=uuid4(), language=Language.SR_LATN, source_url=_ARTICLE
    )
    unknown = AnalyticsPublication(attempt_id=uuid4(), draft_id=uuid4())
    group = _group(
        [
            (ru, _snapshot(now, ru.attempt_id, 120, 12)),
            (en, _snapshot(now, en.attempt_id, 0, 0)),
            (sr, _snapshot(now, sr.attempt_id, 20, 1, source="other.insights")),
            (unknown, None),
        ],
        key=None,
        label="Без темы",
    )
    assert group.publications == 3 and group.deliveries == 4
    impressions = group.metrics[Metric.IMPRESSIONS]
    assert impressions.available == 3 and impressions.unavailable == 1
    assert {total.source: total.value for total in impressions.totals} == {
        "test.insights": 120,
        "other.insights": 20,
    }
    reactions = group.metrics[Metric.REACTIONS]
    assert reactions.available == 3 and all(total.value == 0 for total in reactions.totals)
    assert group.metrics[Metric.COMMENTS].reasons == {"access_denied": 3, "not_collected": 1}
    assert {rate.source: rate.ratio for rate in group.ctr} == {
        "test.insights": 0.1,
        "other.insights": 0.05,
    }
    assert all(rate.deliveries == 1 for rate in group.ctr) and group.engagement == []


@pytest.mark.parametrize("click_url", [None, f"{_ARTICLE}?different=1"])
def test_report_excludes_unverified_clicks(click_url: str | None) -> None:
    now = datetime(2026, 2, 20, tzinfo=UTC)
    publication = AnalyticsPublication(attempt_id=uuid4(), draft_id=uuid4(), source_url=_ARTICLE)
    measurement = _snapshot(now, publication.attempt_id, 120, 12, click_url=click_url)
    group = _group([(publication, measurement)], key=None, label="Без темы")
    assert group.metrics[Metric.CLICKS].available == 0
    assert group.metrics[Metric.CLICKS].reasons == {"unverified_link": 1}
    assert group.metrics[Metric.IMPRESSIONS].totals[0].value == 120
    assert group.ctr == []


@pytest.mark.postgres
async def test_period_reports_use_local_bounds_and_one_sample(
    confirmed_attempt: UUID, database_sessions: Sessions
) -> None:
    await collect_snapshot(database_sessions, confirmed_attempt, uuid4(), {})
    first = datetime(2026, 2, 15, 23, tzinfo=UTC)
    next_week = first + timedelta(days=7)
    now = datetime(2026, 3, 1, 1, tzinfo=UTC)
    principal = Principal(uuid4(), "viewer", None, frozenset({Role.ADMINISTRATOR}))
    async with database_sessions.begin() as session:
        publication = await session.get_one(AnalyticsPublication, confirmed_attempt)
        publication.confirmed_at = first
        session.add_all(
            [
                _snapshot(first - timedelta(seconds=1), confirmed_attempt, 500, 65),
                _snapshot(first + timedelta(days=1), confirmed_attempt, 10, 1),
                _snapshot(next_week - timedelta(seconds=1), confirmed_attempt, 100, 6),
                _snapshot(next_week, confirmed_attempt, 200, 10),
            ]
        )
    async with database_sessions() as session:
        before_first_measurement = await read_report(
            session,
            principal,
            period=ReportPeriod.WEEK,
            group_by=ReportDimension.TOPIC,
            on=first.date() + timedelta(days=1),
            now=first,
        )
        [group] = before_first_measurement.groups
        assert group.metrics[Metric.IMPRESSIONS].reasons == {"not_collected": 1}
        assert group.ctr == []
        for dimension in ReportDimension:
            weekly = await read_report(
                session,
                principal,
                period=ReportPeriod.WEEK,
                group_by=dimension,
                on=date(2026, 2, 19),
                now=now,
            )
            assert weekly.from_date == date(2026, 2, 16)
            assert weekly.until_date == date(2026, 2, 23)
            assert weekly.timezone == "Europe/Belgrade"
            [group] = weekly.groups
            assert group.publications == group.deliveries == 1
            assert group.metrics[Metric.IMPRESSIONS].totals[0].value == 100
            assert group.ctr[0].numerator == 6 and group.ctr[0].denominator == 100
            if dimension is ReportDimension.TOPIC:
                assert group.key is None and group.label == "Без темы"
            elif dimension is ReportDimension.LANGUAGE:
                assert group.key == "ru"
            elif dimension is ReportDimension.PLATFORM:
                assert group.label == "Архивное имя площадки"
        monthly = await read_report(
            session,
            principal,
            period=ReportPeriod.MONTH,
            group_by=ReportDimension.LANGUAGE,
            on=date(2026, 2, 21),
            now=now,
        )
        assert monthly.from_date == date(2026, 2, 1) and monthly.until_date == date(2026, 3, 1)
        assert monthly.groups[0].metrics[Metric.IMPRESSIONS].totals[0].value == 200


@pytest.mark.postgres
async def test_report_api_uses_view_reports_permission(
    publication_client: AsyncClient, confirmed_attempt: UUID, database_sessions: Sessions
) -> None:
    client = publication_client
    await collect_snapshot(database_sessions, confirmed_attempt, uuid4(), {})
    history = await client.get("/api/v1/analytics/publications")
    assert history.status_code == 200, history.text
    assert "X-Total-Count" not in history.headers
    page = await client.get("/api/v1/analytics/publications?include_total=true&offset=1")
    assert page.headers["X-Total-Count"] == "1" and page.json() == []
    [post] = history.json()
    assert post["attempt_id"] == str(confirmed_attempt) and "credential_ref" not in post
    async with database_sessions.begin() as session:
        publication = await session.get_one(AnalyticsPublication, confirmed_attempt)
        confirmed_at = publication.confirmed_at
        session.add_all(
            [
                _snapshot(confirmed_at - timedelta(seconds=1), confirmed_attempt, 500, 65),
                _snapshot(confirmed_at, confirmed_attempt, 120, 12, click_url=None),
            ]
        )
    snapshots = await client.get(f"/api/v1/analytics/publications/{confirmed_attempt}/snapshots")
    assert snapshots.status_code == 200, snapshots.text
    unsupported, unverified = snapshots.json()
    page = await client.get(
        f"/api/v1/analytics/publications/{confirmed_attempt}/snapshots",
        params={"limit": 1, "offset": 1, "include_total": True},
    )
    assert page.headers["X-Total-Count"] == "2"
    assert page.json() == [unverified]
    assert unsupported["metrics"]["clicks"]["reason"] == "unsupported"
    assert unverified["metrics"]["clicks"]["value"] is None
    assert unverified["metrics"]["clicks"]["reason"] == "unverified_link"
    created = await client.post(
        "/api/v1/auth/actors",
        headers=csrf(client),
        json={"login": "author", "password": _AUTHOR_PASSWORD, "roles": ["operator"]},
    )
    assert created.status_code == 201, created.text
    await login(client, "author", _AUTHOR_PASSWORD)
    assert (await client.get("/api/v1/analytics/reports")).status_code == 200
