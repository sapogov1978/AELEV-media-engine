from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from test_editorial_translation import _accept_original
from test_publication_targets import Sessions, _approve_texts, _choose, _platform, _register
from test_publication_targets import editorial_client as editorial_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.editorial import material_probe
from aelev_media_engine.editorial.translation_jobs import TRANSLATION_KIND
from aelev_media_engine.job_models import Job
from aelev_media_engine.jobs import utc_now

_CONTENT = "/api/v1/content"


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("language", "selected", "expected"),
    [
        ("ru", None, {"ru"}),
        ("sr", None, {"sr-Latn"}),
        ("en", None, {"en", "ru", "sr-Latn"}),
        ("en", ["en"], {"en"}),
    ],
)
async def test_external_article_limits_translations_and_destinations(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    language: str,
    selected: list[str] | None,
    expected: set[str],
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    platform = await _register(client, _platform("Редакция", "editorial"))
    result = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "url": "https://publisher.test/article",
            "language": "ru",
            "text": "Рекомендация редакции.",
            "published_at": utc_now().isoformat(),
            "material_language": language,
            "release_languages": selected,
        },
    )
    assert result.status_code == 201, result.text
    draft = result.json()
    assert set(draft["release_languages"]) == expected
    await _approve_texts(client, database_sessions, draft["id"])
    async with database_sessions() as session:
        jobs = await session.scalars(select(Job).where(Job.kind == TRANSLATION_KIND))
        assert {job.payload["target_language"] for job in jobs} == expected - {"ru"}
    preview = await _choose(client, draft["id"], 0, [platform["name"]])
    assert {target["language"] for target in preview["targets"]} == expected
    assert preview["blocker"] is None


async def test_ambiguous_telegram_post_waits_for_article_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(url: str) -> str:
        assert url == "https://t.me/marketresearch/21?embed=1"
        return (
            '<div data-post="marketresearch/21"><div class="tgme_widget_message_text">'
            "Эти публикации предлагают разные подходы к анализу рыночных данных. "
            '<a href="https://publisher.test/report">Отчёт</a>'
            '<a href="https://publisher.test/article">Статья</a></div></div>'
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", fetch)
    assert await material_probe.inspect_material("https://t.me/s/marketresearch/21") == (None, None)


@pytest.mark.postgres
async def test_unknown_language_requires_editor_input(editorial_client: AsyncClient) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    response = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={"url": "https://publisher.test/unknown", "language": "ru", "text": "Комментарий."},
    )
    assert response.status_code == 201, response.text
    draft = response.json()
    path = f"{_CONTENT}/{draft['id']}"
    preview = await client.get(f"/api/v1/approvals/{draft['id']}")
    assert preview.json()["blocker"] == "material_language_required"
    assert preview.json()["available_platform_names"] == []
    review = (await client.get(f"{path}/review")).json()
    blocked = await client.post(
        f"{path}/review",
        headers=csrf(client),
        json={
            "decision": "accepted",
            "expected_version": review["version"],
            "expected_review_token": review["review_token"],
        },
    )
    assert blocked.status_code == 409
    assert "язык внешнего материала" in blocked.json()["detail"]
    updated = await client.put(
        f"{path}/material",
        headers=csrf(client),
        json={"version": draft["version"], "material_language": "ru"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["release_languages"] == ["ru"]
    assert updated.json()["revisions"][0]["id"] != draft["revisions"][0]["id"]
    incompatible = await client.put(
        f"{path}/material",
        headers=csrf(client),
        json={
            "version": updated.json()["version"],
            "material_language": "ru",
            "release_languages": ["en"],
        },
    )
    assert incompatible.status_code == 409, incompatible.text


@pytest.mark.postgres
async def test_english_article_in_russian_telegram_post_uses_direct_link(
    editorial_client: AsyncClient,
    database_sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = "https://t.me/marketresearch/21"
    article = "https://publisher.test/research"

    async def fetch(url: str) -> str | None:
        if url == original + "?embed=1":
            return (
                '<div data-post="marketresearch/20"><div class="tgme_widget_message_text">'
                '<a href="https://publisher.test/other">Другая запись</a></div></div>'
                '<div data-post="marketresearch/21"><div class="tgme_widget_message_text">'
                f'<a href="{article}">Статья об исследовании рынка</a></div></div>'
            )
        assert url == article
        return (
            '<html lang="ru"><nav>'
            + "Вход в личный кабинет, домашняя страница, правила использования. " * 10
            + "</nav><article>This article compares two experiments. "
            "The researchers explain how to validate results using independent data."
            "</article></html>"
        )

    monkeypatch.setattr(material_probe, "fetch_material_page", fetch)
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    response = await client.post(
        f"{_CONTENT}/external",
        headers=csrf(client),
        json={
            "url": original,
            "language": "ru",
            "text": "Сравнение пригодится исследователям.",
            "release_languages": ["en"],
        },
    )
    assert response.status_code == 201, response.text
    draft = response.json()
    assert draft["source_url"] == original and draft["article_url"] == article
    assert draft["material_language"] == "en"
    path = f"{_CONTENT}/{draft['id']}"
    await _accept_original(client, database_sessions, path)
    preview = await client.get(f"/api/v1/approvals/{draft['id']}")
    assert preview.json()["source"]["url"] == article
    async with database_sessions() as session:
        jobs = await session.scalars(select(Job).where(Job.kind == TRANSLATION_KIND))
        [job] = list(jobs)
        assert job.payload["draft_id"] == str(UUID(draft["id"]))
        assert job.payload["target_language"] == "en"
