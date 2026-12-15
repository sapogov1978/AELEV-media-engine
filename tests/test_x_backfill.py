from datetime import UTC, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import editor_principal
from httpx import AsyncClient
from sqlalchemy import select
from test_development_news import _EFFECT, _IMPACT, _event, _source
from test_development_release import _dispatch_due_publications
from test_development_release import development_publication as development_publication
from test_publication_targets import (
    PUBLICATION_FIXTURE_KEY,
    PublicationFixturePublisher,
    Sessions,
    _approve_texts,
    _confirm,
    _platform,
    _qualify_fixture_routes,
    _register,
)
from test_security_api import csrf

from aelev_media_engine.adapters.account_fields import PublishedTextFormat
from aelev_media_engine.adapters.x.formatting import preview_format
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.publication import approval, automatic_worker, media_plan, variants
from aelev_media_engine.publication.automatic_transport import AutomaticDeliveryRequest
from aelev_media_engine.sources.schemas import SourceImportBatch
from aelev_media_engine.sources.service import (
    SOURCE_REVISION_KIND,
    import_source_batch,
    prepare_source_revision,
)
from aelev_media_engine.worker import run_batch

pytestmark = pytest.mark.postgres


async def test_archived_news_gets_a_short_variant_before_first_slot_on_new_platform(
    development_publication: tuple[AsyncClient, PublicationFixturePublisher],
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, publisher = development_publication
    editor = await editor_principal(client, database_sessions)
    now = (
        utc_now()
        .astimezone(ZoneInfo("Europe/Belgrade"))
        .replace(hour=14, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    for module in (automatic_worker, media_plan):
        monkeypatch.setattr(module, "utc_now", lambda: now)
    earlier = await _register(client, _platform("Первая площадка", "initial"))
    await _qualify_fixture_routes(database_sessions, earlier)
    async with database_sessions.begin() as session:
        source = await _source(session, editor, 0)
        batch = await import_source_batch(
            session,
            SourceImportBatch(
                source_id=source.id,
                records=(_event(source, _EFFECT, days_ago=90, name="old"),),
                advance_cursor=True,
                next_cursor="complete",
                initial_complete=True,
            ),
        )
    await run_batch(database_sessions, {SOURCE_REVISION_KIND: prepare_source_revision})
    short = (
        "При остановке очередь забывала об отправках.\n\n"
        "Подтверждения перенесли в базу.\n\n"
        "После перезапуска отправка продолжается без дублей.\n\n"
        "Проверьте это перезапуском между отправками."
    )
    material = await client.post(
        "/api/v1/content/from-source",
        headers=csrf(client),
        json={
            "source_revision_id": str(batch.records[0].revision_id),
            "language": "ru",
            "title": "Перезапуск",
            "text": _EFFECT,
            "reader_impact": _IMPACT,
        },
    )
    assert material.status_code == 201, material.text
    draft_id = material.json()["id"]
    draft_path = f"/api/v1/content/{draft_id}"
    changed = await client.put(
        draft_path + "/release-languages",
        headers=csrf(client),
        json={
            "version": material.json()["version"],
            "languages": ["ru"],
        },
    )
    assert changed.status_code == 200, changed.text
    await _approve_texts(client, database_sessions, draft_id)
    path = f"/api/v1/approvals/{draft_id}"
    current = (await client.get(path)).json()
    original = await _confirm(client, draft_id, current["preview_token"])
    await _dispatch_due_publications(database_sessions, publisher, now)
    original_text = _EFFECT + "\n\n" + _IMPACT
    assert len(publisher.sent) == 1 and publisher.sent[0].text == original_text

    # Первое назначение принимает полный текст, новое применяет правила X.
    def measure(request: AutomaticDeliveryRequest) -> PublishedTextFormat:
        result = preview_format(request)
        return (
            result
            if request.destination_url.startswith("https://new.test/")
            else PublishedTextFormat(result.text, result.used, 4096, result.unit)
        )

    def formatters(keys: set[str]) -> dict[str, variants.Formatter]:
        return {PUBLICATION_FIXTURE_KEY: measure} if PUBLICATION_FIXTURE_KEY in keys else {}

    monkeypatch.setattr(approval, "variant_formatters", formatters)
    monkeypatch.setattr(variants, "variant_formatters", formatters)
    newer = await _register(client, _platform("Новая площадка", "new"))
    await _qualify_fixture_routes(database_sessions, newer)
    now += timedelta(days=1)
    preview = (await client.get(path)).json()
    assert preview["approval"]["current"] and preview["approval"]["id"] == original["id"]
    pending = next(
        item for item in preview["destination_texts"] if item["platform_name"] == newer["name"]
    )
    assert pending["state"] == "over_limit"
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert len(publisher.sent) == 1
    async with database_sessions() as session:
        work = await session.scalar(
            select(Job.id).where(
                Job.kind == variants.VARIANT_JOB, Job.idempotency_key == pending["fingerprint"]
            )
        )
    assert work is not None
    accepted = await client.post(
        f"{path}/variants/{pending['destination_id']}",
        headers=csrf(client),
        json={"fingerprint": pending["fingerprint"], "title": pending["title"], "text": short},
    )
    assert accepted.status_code == 200, accepted.text
    await _dispatch_due_publications(database_sessions, publisher, now)
    assert [(item.destination_url, item.text) for item in publisher.sent] == [
        (next(d["url"] for d in earlier["destinations"] if d["language"] == "ru"), original_text),
        (next(d["url"] for d in newer["destinations"] if d["language"] == "ru"), short),
    ]
