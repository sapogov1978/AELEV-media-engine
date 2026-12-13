from uuid import UUID

import pytest
from conftest import run_cli
from httpx import AsyncClient
from test_editorial_api import _editorial_token
from test_editorial_api import editorial_client as editorial_client
from test_security_api import _OWNER_PASSWORD, create_owner, csrf, login

from aelev_media_engine.config import Settings

pytestmark = pytest.mark.postgres

_TAGS = "/api/v1/tags"
_CONTENT = "/api/v1/content"
_INITIAL_TAGS = {
    "#MarketIntelligence",
    "#ComplexSystems",
    "#DecisionMaking",
    "#DataDiscovery",
    "#SignalDetection",
    "#KnowlegeGraph",
    "#SystemArchitecture",
    "#Engineering",
    "#ProductDevelopment",
    "#Infrastucture",
    "#AI",
    "#ML",
    "#Research",
    "#FinansialMarkets",
    "#MarketDynamics",
    "#Economics",
    "#Experimentation",
    "#Validation",
    "#SystemsThinking",
}


async def test_catalog_seeds_tags_and_limits_mutation_to_editors(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    assert (await client.get(_TAGS)).status_code == 401
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    owner = csrf(client)
    author = await _editorial_token(client, "tag-author")

    listing = await client.get(_TAGS, headers=author)
    assert listing.status_code == 200, listing.text
    seeds = listing.json()
    assert {tag["name"] for tag in seeds} == _INITIAL_TAGS
    assert len({UUID(tag["id"]) for tag in seeds}) == len(seeds) == len(_INITIAL_TAGS)

    data = {"name": "PriceDiscovery"}
    assert (await client.post(_TAGS, headers=author, json=data)).status_code == 403
    assert (
        await client.post(_TAGS, headers=owner, json={"name": "Price discovery"})
    ).status_code == 422
    added = await client.post(_TAGS, headers=owner, json=data)
    assert added.status_code == 201, added.text
    tag = added.json()
    assert tag["name"] == "#PriceDiscovery"
    url = f"{_TAGS}/{tag['id']}"
    read = await client.get(url, headers=author)
    assert read.status_code == 200 and read.json() == tag

    assert (
        await client.post(_TAGS, headers=owner, json={"name": "#pricediscovery"})
    ).status_code == 409
    assert (await client.patch(url, headers=author, json={"name": "NewTag"})).status_code == 403
    assert (await client.delete(url, headers=author)).status_code == 403
    assert (await client.patch(url, headers=owner, json={"name": "RESEARCH"})).status_code == 409
    renamed = await client.patch(
        url, headers=owner, json={"name": "#PriceFormation", "expected_name": tag["name"]}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json() == {"id": tag["id"], "name": "#PriceFormation"}
    stale_rename = await client.patch(
        url, headers=owner, json={"name": "#OrderFlow", "expected_name": tag["name"]}
    )
    assert stale_rename.status_code == 409
    stale_delete = await client.delete(url, headers=owner, params={"expected_name": tag["name"]})
    assert stale_delete.status_code == 409
    assert (await client.get(url)).json() == renamed.json()
    deleted = await client.delete(url, headers=owner, params={"expected_name": "#PriceFormation"})
    assert deleted.status_code == 204
    assert (await client.get(url)).status_code == 404
    long_tag = "ΐ" * 64
    maximum = await client.post(_TAGS, headers=owner, json={"name": long_tag})
    assert maximum.status_code == 201, maximum.text
    assert maximum.json()["name"] == f"#{long_tag}"
    removed = await client.delete(f"{_TAGS}/{maximum.json()['id']}", headers=owner)
    assert removed.status_code == 204, removed.text
    assert (await client.get(_TAGS)).json() == seeds


async def test_draft_tag_choice_checks_version_and_keeps_names_after_catalog_edits(
    editorial_client: AsyncClient,
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    owner = csrf(client)
    author = await _editorial_token(client, "draft-author", "editor")
    draft = await client.post(
        _CONTENT,
        headers=author,
        json={"language": "ru", "title": "Ликвидность", "text": "Изучаем ликвидность рынка."},
    )
    assert draft.status_code == 201, draft.text
    initial = draft.json()
    assert initial["tags"] == [] and initial["version"] == 1
    url = f"{_CONTENT}/{initial['id']}"
    choice_url = f"{url}/tags"

    for invalid_tags in (
        ["#AI"],
        ["#AI", "#ai"],
        ["#AI", "#UnavailableTag"],
        ["#AI", "#ML", "#Research", "#Validation", "#Engineering", "#Economics"],
    ):
        response = await client.put(
            choice_url, headers=author, json={"version": 1, "tags": invalid_tags}
        )
        assert response.status_code == 422, response.text
        if len(invalid_tags) > 5:
            assert response.json()["detail"] == (
                "Можно выбрать не более 5 хештегов. Снимите лишние отметки."
            )
    assert (await client.get(url, headers=author)).json() == initial

    selection = {"version": 1, "tags": ["validation", "#signalDetection", "ai"]}
    saved = await client.put(choice_url, headers=author, json=selection)
    assert saved.status_code == 200, saved.text
    current = saved.json()
    assert current["tags"] == ["#Validation", "#SignalDetection", "#AI"]
    assert current["version"] == 2
    replay = await client.put(choice_url, headers=author, json=selection)
    assert replay.status_code == 200 and replay.json() == current
    stale = await client.put(
        choice_url, headers=author, json={"version": 1, "tags": ["#AI", "#Validation"]}
    )
    assert stale.status_code == 409, stale.text

    catalog = {tag["name"]: tag["id"] for tag in (await client.get(_TAGS)).json()}
    rename = await client.patch(
        f"{_TAGS}/{catalog['#AI']}", headers=owner, json={"name": "ArtificialIntelligence"}
    )
    assert rename.status_code == 200, rename.text
    assert (
        await client.delete(f"{_TAGS}/{catalog['#Validation']}", headers=owner)
    ).status_code == 204
    assert (await client.get(url, headers=author)).json() == current

    cleared = await client.put(choice_url, headers=author, json={"version": 2, "tags": []})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["version"] == 3 and cleared.json()["tags"] == []


async def test_four_and_five_tags_survive_reload_and_block_lossy_downgrade(
    editorial_client: AsyncClient, migrated_schema: Settings
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    headers = csrf(client)
    draft = await client.post(
        _CONTENT, headers=headers, json={"language": "ru", "text": "Проверка выбора тегов."}
    )
    url = f"{_CONTENT}/{draft.json()['id']}"
    tags = ["#AI", "#ML", "#Research", "#Validation", "#Engineering"]
    previous = "0075_control_route_versions"

    async def save(count: int, version: int) -> None:
        response = await client.put(
            f"{url}/tags", headers=headers, json={"version": version, "tags": tags[:count]}
        )
        assert response.status_code == 200, response.text
        assert response.json()["tags"] == tags[:count]

    await save(3, 1)
    run_cli(migrated_schema, "alembic", "downgrade", previous)
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    assert (await client.get(url)).json()["tags"] == tags[:3]
    await save(4, 2)
    assert (await client.get(url)).json()["tags"] == tags[:4]
    await save(5, 3)
    with pytest.raises(AssertionError, match="Нельзя откатить схему"):
        run_cli(migrated_schema, "alembic", "downgrade", previous)
    assert (await client.get(url)).json()["tags"] == tags


async def test_tag_migration_preserves_existing_draft_and_refuses_to_drop_selected_tags(
    editorial_client: AsyncClient, migrated_schema: Settings
) -> None:
    client = editorial_client
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    owner = csrf(client)
    draft = await client.post(
        _CONTENT, headers=owner, json={"language": "ru", "text": "Черновик до обновления."}
    )
    assert draft.status_code == 201, draft.text
    before = draft.json()
    url = f"{_CONTENT}/{before['id']}"

    previous = "0030_optional_destination_url"
    run_cli(migrated_schema, "alembic", "downgrade", previous)
    run_cli(migrated_schema, "alembic", "upgrade", "head")
    assert (await client.get(url)).json() == before

    selected = await client.put(
        f"{url}/tags", headers=owner, json={"version": 1, "tags": ["#AI", "#ML"]}
    )
    assert selected.status_code == 200, selected.text
    with pytest.raises(AssertionError, match="Нельзя откатить схему с хештегами в черновиках"):
        run_cli(migrated_schema, "alembic", "downgrade", previous)
    assert (await client.get(url)).json() == selected.json()
