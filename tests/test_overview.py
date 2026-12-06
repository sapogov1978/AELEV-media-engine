import pytest
from httpx import AsyncClient
from test_publication_media_plan import _external
from test_publication_targets import Sessions, _approve_texts, _confirm, _new_draft
from test_security_api import _OWNER_PASSWORD, create_owner, login
from test_security_api import client as client
from test_security_api import web_app as web_app

from aelev_media_engine.analytics.audience import AudienceOverview, AudienceTarget
from aelev_media_engine.jobs import utc_now


@pytest.mark.postgres
async def test_overview_summarizes_queued_posts_without_counting_unapproved_drafts(
    client: AsyncClient, database_sessions: Sessions
) -> None:
    queue = "/api/v1/overview/queue"
    audience = "/api/v1/overview/audience"
    assert (await client.get(queue)).status_code == 401
    assert (await client.get(audience)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    assert (await client.get(audience)).json()["channels"] == 0
    await _new_draft(client, "Пост пока ждёт согласования.")
    own = await _new_draft(client, "Согласованный пост редакции.")
    await _approve_texts(client, database_sessions, own)
    external = await _external(client, database_sessions, "overview", utc_now())
    for draft_id in (own, external):
        preview = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
        await _confirm(client, draft_id, preview["preview_token"])
    result = await client.get(queue)
    assert result.status_code == 200, result.text
    assert result.json() == {
        "paused": False,
        "counts": {"destinations": 2},
        "sources": [
            {"name": "original.test", "counts": {"destinations": 1}},
            {"name": "Собственные посты", "counts": {"destinations": 1}},
        ],
    }


async def test_subscribers_sum_by_platform_without_turning_missing_counts_into_zero() -> None:
    calls = 0

    async def read_count() -> int:
        nonlocal calls
        calls += 1
        return 20

    async def read_zero() -> int:
        return 0

    first = "https://t.me/first"
    second = "https://t.me/second"
    overview = AudienceOverview({("a", first): read_count, ("b", second): read_zero})
    targets = (
        AudienceTarget("Telegram", first, "a"),
        AudienceTarget("Telegram", first, "a"),
        AudienceTarget("Telegram", second, "b"),
        AudienceTarget("Viber", "https://invite.viber.com/?g2=fixture", None),
    )
    result = await overview.read(targets)
    assert result["subscribers"] == 20 and result["channels"] == 3 and result["measured"] == 2
    assert result["platforms"] == [
        {"name": "Telegram", "subscribers": 20, "measured": 2, "channels": 2},
        {"name": "Viber", "subscribers": None, "measured": 0, "channels": 1},
    ]
    assert await overview.read(targets) == result and calls == 1
    zero_result = await overview.read((targets[2],))
    assert zero_result["subscribers"] == 0 and zero_result["measured"] == 1
