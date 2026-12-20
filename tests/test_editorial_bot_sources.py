import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_editorial_bot_commands import EditorChat
from test_editorial_bot_ingress import _EDITOR, _actor, _bot_buttons
from test_editorial_bot_ingress import editorial_bot_client as editorial_bot_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.source_adapters.contracts import SourceRateLimited
from aelev_media_engine.source_adapters.runtime import RepositoryLocation
from aelev_media_engine.source_sync import ExternalSourceResolution
from aelev_media_engine.sources import api as sources_api
from aelev_media_engine.sources.schemas import SourceDraft, SourceKind

pytestmark = pytest.mark.postgres
_REPOSITORY = "https://github.com/owner/AELEV-news"
_EXTERNAL = "https://news.example.test/feed"


async def _linked_editor(client: AsyncClient) -> EditorChat:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    await _actor(client, "editor", "editor", _EDITOR)
    return EditorChat(client)


@pytest.mark.parametrize(
    "section,address",
    [
        ("internal", _REPOSITORY),
        ("external", _EXTERNAL),
    ],
)
async def test_bot_manages_each_source_registry(
    editorial_bot_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, section: str, address: str
) -> None:
    client = editorial_bot_client
    chat = await _linked_editor(client)
    backend = f"/api/v1/sources/{section}"
    lookups = []

    async def repository(
        location: RepositoryLocation, *, sessions: async_sessionmaker[AsyncSession]
    ) -> SourceDraft:
        assert location.url == _REPOSITORY
        lookups.append(location.url)
        return SourceDraft(
            adapter="github",
            external_id="42",
            display_name="AELEV News",
            url=f"{location.url}/blob/main/CHANGELOG.md",
            kind=SourceKind.DEVELOPMENT,
        )

    async def external(url: str) -> ExternalSourceResolution:
        assert url == _EXTERNAL
        lookups.append(url)
        return ExternalSourceResolution(
            SourceDraft(adapter="web", external_id="42", display_name="News", url=url),
            True,
        )

    monkeypatch.setattr(sources_api, "resolve_repository", repository)
    monkeypatch.setattr(sources_api, "resolve_external_source", external)
    menu = await chat.type(f"/{section}_sources")
    assert "пока нет источников" in menu["text"]
    assert not any("url" in button for button in _bot_buttons(menu).values())
    await chat.press(menu, "Добавить источник")
    added = await chat.type(address)
    assert address in added["text"]
    [record] = (await client.get(backend)).json()
    assert record["enabled"] is (section == "external")
    assert lookups == [address]
    if section == "external":
        assert "Включён" in added["text"]
        assert "Разрешить анализ" not in _bot_buttons(added)
        policy = await client.get(f"{backend}/{record['id']}/diagnostics")
        assert set(policy.json()["permissions"]) == {"view", "store", "model"}
        added = await chat.press(added, "Выключить")
    assert "Выключен" in added["text"]

    deleting = await chat.press(added, "Удалить")
    assert "все его неопубликованные материалы?" in deleting["text"]
    assert "Постов к удалению — 0" in deleting["text"]
    enabled = await chat.press(added, "Включить")
    assert "Включён" in enabled["text"]
    assert "устарела" in (await chat.press(deleting, "Да, удалить"))["text"]
    assert (await client.get(f"{backend}/{record['id']}")).json()["enabled"] is True

    disabled = await chat.press(enabled, "Выключить")
    assert "Выключен" in disabled["text"]
    await chat.press(disabled, "Изменить адрес")
    switched_in_web = await client.put(
        f"{backend}/{record['id']}/enabled", headers=csrf(client), json={"enabled": True}
    )
    assert switched_in_web.status_code == 200
    assert "устарела" in (await chat.type(address))["text"]
    assert lookups == [address]
    listing = await chat.type(f"/{section}_sources")
    [entry] = [label for label in _bot_buttons(listing) if label.endswith("· Включён")]
    assert entry.startswith(record["display_name"])
    disabled = await chat.press(await chat.press(listing, entry), "Выключить")
    await chat.press(disabled, "Изменить адрес")
    edited = await chat.type(address)
    assert "Адрес сохранён" in edited["text"]
    assert (await client.get(backend)).json() == [{**record, "enabled": False}]
    assert lookups == [address, address]

    listing = await chat.press(edited, "К списку")
    [entry] = [label for label in _bot_buttons(listing) if label.endswith("· Выключен")]
    opened = await chat.press(listing, entry)
    assert address in opened["text"]
    deleted = await chat.press(await chat.press(opened, "Удалить"), "Да, удалить")
    assert "Источник удалён" in deleted["text"]
    assert (await client.get(backend)).json() == []


async def test_source_provider_limit_preserves_an_open_bot_input(
    editorial_bot_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _linked_editor(editorial_bot_client)
    calls = 0

    async def repository(
        location: RepositoryLocation, *, sessions: async_sessionmaker[AsyncSession]
    ) -> SourceDraft:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SourceRateLimited()
        return SourceDraft(
            adapter="github",
            external_id="42",
            display_name="AELEV News",
            url=f"{location.url}/blob/main/CHANGELOG.md",
            kind=SourceKind.DEVELOPMENT,
        )

    monkeypatch.setattr(sources_api, "resolve_repository", repository)
    await chat.press(await chat.type("/internal_sources"), "Добавить источник")
    assert "GitHub временно ограничил запросы" in (await chat.type(_REPOSITORY))["text"]
    assert "Источник добавлен" in (await chat.type(_REPOSITORY))["text"]
    assert calls == 2


async def test_bot_manages_tags_with_shared_web_registry_and_rejects_stale_actions(
    editorial_bot_client: AsyncClient,
) -> None:
    client = editorial_bot_client
    chat = await _linked_editor(client)
    menu = await chat.type("/tags")
    next_page = await chat.press(menu, "Далее")
    assert "Назад" in _bot_buttons(next_page)
    await chat.press(next_page, "Добавить хештег")
    assert "знак подчёркивания" in (await chat.type("Wrong Tag"))["text"]
    assert "таким именем уже существует" in (await chat.type("#AI"))["text"]
    created = await chat.type("#AeleveTag")
    assert "#AeleveTag" in created["text"]
    initial_listing = (await client.get("/api/v1/tags")).json()
    record = next(tag for tag in initial_listing if tag["name"] == "#AeleveTag")
    path = f"/api/v1/tags/{record['id']}"

    confirmation = await chat.press(created, "Удалить")
    edited = await client.patch(path, headers=csrf(client), json={"name": "#AeleveNewTag"})
    assert edited.status_code == 200
    assert "устарела" in (await chat.press(confirmation, "Да, удалить"))["text"]
    listing = await chat.type("/tags")
    edited_card = await chat.press(listing, "#AeleveNewTag")
    await chat.press(edited_card, "Переименовать")
    renamed = await chat.type("#AeleveFinalTag")
    assert (await client.get(path)).json()["name"] == "#AeleveFinalTag"

    current = await chat.press(renamed, "Удалить")
    removed = await chat.press(current, "Да, удалить")
    assert "Хештег удалён" in removed["text"]
    assert (await client.get(path)).status_code == 404


async def test_bot_rechecks_public_channel_when_enabling_candidate(
    editorial_bot_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = editorial_bot_client
    chat = await _linked_editor(client)
    address = "https://t.me/briefs"
    lookups = 0

    async def external(url: str) -> ExternalSourceResolution:
        nonlocal lookups
        assert url == address
        lookups += 1
        return ExternalSourceResolution(
            SourceDraft(adapter="telegram", external_id="@briefs", display_name="@briefs", url=url),
            lookups == 2,
        )

    monkeypatch.setattr(sources_api, "resolve_external_source", external)
    menu = await chat.type("/external_sources")
    await chat.press(menu, "Добавить источник")
    added = await chat.type(address)
    assert "Выключен" in added["text"]
    enabled = await chat.press(added, "Включить")
    assert "Включён" in enabled["text"] and lookups == 2
    [source] = (await client.get("/api/v1/sources/external")).json()
    assert source["enabled"] and source["url"] == address
