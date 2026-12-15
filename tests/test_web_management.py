import asyncio
import re
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from test_publication_targets import Sessions, _approve_texts
from test_security_api import _AUTHOR_PASSWORD, _OWNER_PASSWORD, create_owner, csrf, login
from test_security_api import client as client
from test_security_api import web_app as web_app

from aelev_media_engine import web
from aelev_media_engine.editorial.models import DraftReviewSession
from aelev_media_engine.jobs import utc_now
from aelev_media_engine.security.sessions import CSRF_COOKIE, SESSION_COOKIE, SESSION_LIFETIME

pytestmark = pytest.mark.postgres


async def test_draft_review_session_protects_against_concurrent_changes(
    client: AsyncClient, web_app: FastAPI, database_sessions: Sessions
) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    for name, role in [("second-editor", "editor"), ("other-author", "operator")]:
        response = await client.post(
            "/api/v1/auth/actors",
            headers=csrf(client),
            json={"login": name, "password": _AUTHOR_PASSWORD, "roles": [role]},
        )
        assert response.status_code == 201, response.text
    original = {"language": "ru", "title": "Исследование рынка", "text": "Текст до обзора."}
    response = await client.post("/api/v1/content", headers=csrf(client), json=original)
    assert response.status_code == 201, response.text
    draft_id = response.json()["id"]
    draft_path = f"/api/v1/content/{draft_id}"
    path = f"{draft_path}/review-session"
    presence_path = f"/api/v1/content/review-sessions?draft_id={draft_id}"
    review = (await client.get(f"{draft_path}/review")).json()
    preview = (await client.get(f"/api/v1/approvals/{draft_id}")).json()
    headers = csrf(client)
    owner_workspace, second_workspace = str(uuid4()), str(uuid4())
    async with AsyncClient(
        transport=ASGITransport(app=web_app),
        base_url="https://editor.test",
    ) as second:
        await login(second, "second-editor", _AUTHOR_PASSWORD)
        second_headers = csrf(second)
        owner, challenger = await asyncio.gather(
            client.put(path, headers=headers, json={"workspace_id": owner_workspace}),
            second.put(path, headers=second_headers, json={"workspace_id": second_workspace}),
        )
        assert owner.status_code == challenger.status_code == 200
        first_won = owner.json()["acquired"]
        assert challenger.json()["acquired"] is not first_won
        winner, loser = (client, second) if first_won else (second, client)
        winner_workspace = owner_workspace if first_won else second_workspace
        loser_workspace = second_workspace if first_won else owner_workspace
        reviewer = "owner" if first_won else "second-editor"
        [presence] = (await loser.get(presence_path)).json()
        assert presence["editor"] == reviewer and not presence["mine"]
        assert (await loser.get(draft_path)).status_code == 200
        assert (
            await winner.put(
                path,
                headers=csrf(winner),
                json={"workspace_id": str(uuid4())},
            )
        ).json()["acquired"] is False
        for method, url, payload in [
            ("PATCH", draft_path, {**original, "text": "Чужая правка", "version": 1}),
            (
                "POST",
                f"{draft_path}/review",
                {
                    "expected_version": 1,
                    "expected_review_token": review["review_token"],
                    "decision": "rejected",
                    "reason": "Отклоняю.",
                },
            ),
            (
                "POST",
                f"/api/v1/approvals/{draft_id}",
                {
                    "expected_preview_token": preview["preview_token"],
                },
            ),
        ]:
            result = await loser.request(method, url, headers=csrf(loser), json=payload)
            assert result.status_code == 409 and reviewer in result.json()["detail"], result.text
        assert (await loser.get(f"{draft_path}/review")).json()["version"] == review["version"]
        assert (
            await loser.delete(
                path,
                params={"workspace_id": winner_workspace},
                headers=csrf(loser),
            )
        ).status_code == 204
        assert (await loser.get(presence_path)).json()
        assert (
            await winner.delete(
                path,
                params={"workspace_id": winner_workspace},
                headers=csrf(winner),
            )
        ).status_code == 204
        assert not (await loser.get(presence_path)).json()
        assert (
            await loser.put(
                path,
                headers=csrf(loser),
                json={"workspace_id": loser_workspace},
            )
        ).json()["acquired"]
        async with database_sessions.begin() as session:
            active = await session.get_one(DraftReviewSession, UUID(draft_id))
            active.expires_at = utc_now() - timedelta(seconds=1)
        assert (
            await winner.put(
                path,
                headers=csrf(winner),
                json={"workspace_id": winner_workspace},
            )
        ).json()["acquired"]
        updated = await winner.patch(
            draft_path,
            headers=csrf(winner),
            json={**original, "version": 1},
        )
        assert updated.status_code == 200, updated.text

    await login(client, "other-author", _AUTHOR_PASSWORD)
    [visible] = (await client.get(presence_path)).json()
    assert not visible["mine"]
    assert (
        await client.put(path, headers=csrf(client), json={"workspace_id": str(uuid4())})
    ).status_code == 403


async def test_panel_uses_browser_session_and_private_pages(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    anonymous = await client.get("/manage")
    assert anonymous.status_code == 303 and anonymous.headers["location"] == "/manage/login"
    entrance = await client.get("/manage/login")
    assert entrance.status_code == 200
    assert "Вход" in entrance.text and 'autocomplete="current-password"' in entrance.text
    assert 'data-destination="/manage"' in entrance.text
    assert "/manage/assets/manage.js" in entrance.text
    assert "'unsafe-inline'" not in entrance.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in entrance.headers["content-security-policy"]
    assert entrance.headers["cache-control"] == "no-store"

    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    page = await client.get("/manage")
    assert page.status_code == 200, page.text
    assert "<h1>Обзор</h1>" in page.text
    assert 'id="language-settings"' not in page.text
    for section in (
        "settings",
        "internal-sources",
        "external-sources",
        "tags",
        "posts",
        "distribution",
    ):
        assert f'href="/manage/{section}"' in page.text
    assert 'href="/manage/approvals"' not in page.text
    assert '<a href="/manage/distribution">Медиаплан</a>' in page.text
    assert page.headers["cache-control"] == "no-store"
    assert client.cookies[SESSION_COOKIE] not in page.text
    assert client.cookies[CSRF_COOKIE] not in page.text
    assert _OWNER_PASSWORD not in page.text

    for moved in ("platforms", "users", "adapter-requests", "languages"):
        assert f'href="/manage/{moved}"' not in page.text
    settings = await client.get("/manage/settings")
    assert '<form class="card stack setup-form" id="installation-form"' in settings.text
    for tab in ("installation", "users", "platforms", "languages"):
        assert f'href="/manage/settings/{tab}"' in settings.text
        assert (await client.get(f"/manage/settings/{tab}")).status_code == 200
    languages = await client.get("/manage/languages")
    assert languages.status_code == 200
    assert "<h1>Настройки</h1>" in languages.text
    assert 'href="/manage/settings/languages" aria-current="page"' in languages.text
    assert 'id="language-settings"' in languages.text
    assert (await client.get("/manage/assets/languages.js")).status_code == 200

    media_plan = await client.get("/manage/distribution")
    assert media_plan.status_code == 200
    assert "<h1>Медиаплан</h1>" in media_plan.text

    sources = await client.get("/manage/external-sources")
    assert sources.status_code == 200, sources.text
    assert "Добавить источник" in sources.text
    assert "Отбор материалов" not in sources.text

    expired = utc_now() + SESSION_LIFETIME + timedelta(seconds=1)
    monkeypatch.setattr(web, "utc_now", lambda: expired)
    session_expired = await client.get("/manage/users")
    assert session_expired.status_code == 303
    assert session_expired.headers["location"] == "/manage/login?section=users"


async def test_panel_login_returns_to_a_known_section(client: AsyncClient) -> None:
    anonymous = await client.get("/manage/tags")
    assert anonymous.status_code == 303
    assert anonymous.headers["location"] == "/manage/login?section=tags"
    entrance = await client.get(anonymous.headers["location"])
    assert 'data-destination="/manage/tags"' in entrance.text
    for section in ("unknown", "/manage/tags", "https://example.org"):
        invalid = await client.get("/manage/login", params={"section": section})
        assert 'data-destination="/manage"' in invalid.text
        assert section not in invalid.text

    previous_login = await client.get("/manage/login?section=approvals")
    assert 'data-destination="/manage/posts"' in previous_login.text
    previous_page = await client.get("/manage/approvals", follow_redirects=True)
    assert 'data-destination="/manage/posts"' in previous_page.text
    unknown_route = await client.get("/manage/unknown")
    assert unknown_route.status_code == 404 and "location" not in unknown_route.headers

    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    draft_id = uuid4()
    previous_link = await client.get(f"/manage/approvals?post={draft_id}")
    assert previous_link.status_code == 303
    assert previous_link.headers["location"] == f"/manage/posts?post={draft_id}"
    posts = await client.get(previous_link.headers["location"])
    assert posts.status_code == 200
    assert "<h1>Посты</h1>" in posts.text

    page = await client.get("/manage/tags")
    assert page.status_code == 200
    assert 'data-login-url="/manage/login?section=tags"' in page.text
    assert 'href="/manage/tags" aria-current="page"' in page.text
    assert 'id="add-tag"' in page.text
    assert 'type="submit" class="primary">Добавить тег</button>' in page.text
    asset = await client.get("/manage/assets/tags.js")
    assert asset.status_code == 200 and "export async function mountTags" in asset.text


async def test_editor_panel_obeys_permissions_and_csrf_for_changes(client: AsyncClient) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    created = await client.post(
        "/api/v1/auth/actors",
        headers=csrf(client),
        json={"login": "editor", "password": _AUTHOR_PASSWORD, "roles": ["editor"]},
    )
    assert created.status_code == 201, created.text
    await login(client, "editor", _AUTHOR_PASSWORD)
    page = await client.get("/manage")
    assert page.status_code == 200
    assert 'href="/manage/users"' not in page.text
    assert "<h1>Обзор</h1>" in page.text
    page = await client.get("/manage/internal-sources")
    assert "<h1>Внутренние источники</h1>" in page.text
    internal_link = 'href="/manage/internal-sources" aria-current="page">Внутренние источники</a>'
    assert internal_link in page.text
    assert "<summary>Добавить репозиторий</summary>" in page.text
    assert "Адрес репозитория" in page.text
    settings = await client.get("/manage/settings")
    assert 'id="adapter-requests"' in settings.text
    assert 'href="/manage/settings/languages"' in settings.text
    for tab in ("users", "installation"):
        assert f'href="/manage/settings/{tab}"' not in settings.text
        assert (await client.get(f"/manage/settings/{tab}")).status_code == 403
    assert (await client.get("/manage/users")).status_code == 403
    assert (await client.get("/api/v1/auth/actors")).status_code == 403
    assert (await client.get("/api/v1/sources/internal")).json() == []
    assert (await client.get("/api/v1/sources/external")).json() == []

    for path in (
        "/manage/settings/platforms",
        "/manage/platforms",
        "/manage/adapter-requests",
        "/manage/settings/adapter-requests",
    ):
        page = await client.get(path)
        assert page.status_code == 200
        assert (
            'href="/manage/settings/platforms" aria-current="page">Площадки и адаптеры' in page.text
        )
        assert 'href="/manage/settings" aria-current="page"' in page.text
        assert page.text.count('id="records"') == 1
        assert 'id="add-platform"' in page.text and 'id="adapter-catalog"' in page.text
        assert (
            page.text.index("Добавить площадку")
            < page.text.index("Заявки на адаптеры")
            < page.text.index("Готовые адаптеры")
        )
    catalog = (await client.get("/api/v1/channels/adapters")).json()
    names = {item["key"]: item["display_name"] for item in catalog}
    assert names["telegram"] == "Telegram"
    assert names["viber"] == "Viber"
    data = {
        "name": "Редакционная площадка",
        "destinations": [
            {"language": "ru", "url": "https://platform.example/ru"},
            {"language": "en", "enabled": False},
            {"language": "sr-Latn", "enabled": False},
        ],
    }
    rejected = await client.post("/api/v1/channels", json=data)
    assert rejected.status_code == 403
    assert (await client.get("/api/v1/channels")).json() == []
    added = await client.post("/api/v1/channels", headers=csrf(client), json=data)
    assert added.status_code == 201, added.text
    [request] = (await client.get("/api/v1/channels/adapter-requests")).json()
    assert request["platform_id"] == added.json()["id"]
    assert request["destinations"] == [{"language": "ru", "url": "https://platform.example/ru"}]

    assert (await client.post("/api/v1/auth/logout", headers=csrf(client))).status_code == 204
    assert (await client.get("/manage/platforms")).status_code == 303


async def test_panel_tag_management_uses_editor_permissions_and_csrf(client: AsyncClient) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    for login_name, role in (("editor", "editor"), ("operator", "operator")):
        created = await client.post(
            "/api/v1/auth/actors",
            headers=csrf(client),
            json={"login": login_name, "password": _AUTHOR_PASSWORD, "roles": [role]},
        )
        assert created.status_code == 201, created.text
    tags_url = "/api/v1/tags"
    await login(client, "operator", _AUTHOR_PASSWORD)
    tag_page = await client.get("/manage/tags")
    assert tag_page.status_code == 200 and 'id="add-tag"' not in tag_page.text
    tag_input = {"name": "#EditorialPanel"}
    assert (await client.post(tags_url, headers=csrf(client), json=tag_input)).status_code == 403

    await login(client, "editor", _AUTHOR_PASSWORD)
    assert (await client.get("/manage/tags")).status_code == 200
    assert (await client.post(tags_url, json=tag_input)).status_code == 403
    added = await client.post(tags_url, headers=csrf(client), json=tag_input)
    assert added.status_code == 201, added.text
    tag = added.json()
    assert tag in (await client.get(tags_url)).json()
    item_url = f"{tags_url}/{tag['id']}"
    renamed = await client.patch(item_url, headers=csrf(client), json={"name": "#UpdatedTag"})
    assert renamed.status_code == 200
    assert (await client.get(item_url)).json()["name"] == "#UpdatedTag"
    assert (await client.delete(item_url, headers=csrf(client))).status_code == 204
    assert (await client.get(item_url)).status_code == 404


async def test_panel_menu_and_post_approval_follow_roles(
    client: AsyncClient, database_sessions: Sessions
) -> None:
    owner = await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    for role in ("administrator", "editor", "operator"):
        created = await client.post(
            "/api/v1/auth/actors",
            headers=csrf(client),
            json={"login": role, "password": _AUTHOR_PASSWORD, "roles": [role]},
        )
        assert created.status_code == 201, created.text

    common = ["internal-sources", "external-sources", "tags", "posts"]
    scenarios = {
        "administrator": [
            ["overview"],
            [*common, "distribution"],
            ["reports", "settings"],
            ["selection", "system"],
            ["profile"],
        ],
        "editor": [
            ["overview"],
            [*common, "distribution"],
            ["reports", "settings"],
            ["selection", "system"],
            ["profile"],
        ],
        "operator": [["overview"], common, ["reports", "settings"], ["profile"]],
    }
    for role, expected_menu in scenarios.items():
        await login(client, role, _AUTHOR_PASSWORD)
        page = await client.get("/manage")
        nav = page.text.split('<nav aria-label="Управление">', 1)[1].split("</nav>", 1)[0]
        assert [re.findall(r'href="/manage/([^"]+)"', group) for group in nav.split("<hr>")] == (
            expected_menu
        )
        visible = {name for group in expected_menu for name in group}
        visible.add("languages")
        if role != "operator":
            visible.update({"platforms", "adapter-requests"})
        if role == "administrator":
            visible.add("users")
        for section in (
            *common,
            "platforms",
            "distribution",
            "reports",
            "selection",
            "system",
            "adapter-requests",
            "languages",
            "users",
            "settings",
        ):
            response = await client.get(f"/manage/{section}")
            assert response.status_code == (200 if section in visible else 403)
        assert (await client.get("/api/v1/sources/internal")).status_code == 200
        assert (await client.get("/api/v1/sources/external")).status_code == 200
        audit = await client.get("/api/v1/system/audit")
        assert audit.status_code == (200 if role == "administrator" else 403)
        access = await client.get(f"/api/v1/auth/actors/{owner}/access")
        assert access.status_code == (200 if role == "administrator" else 403)
        if role != "administrator":
            revoke = await client.delete(
                f"/api/v1/auth/actors/{owner}/sessions", headers=csrf(client)
            )
            assert revoke.status_code == 403
        if role == "operator":
            source_path = f"/api/v1/sources/external/{owner}"
            assert (await client.get(source_path + "/diagnostics")).status_code == 403
            policy = await client.put(source_path + "/permissions", headers=csrf(client), json={})
            assert policy.status_code == 403
        for resource in (
            "/system",
            "/system/jobs",
            "/system/errors",
            "/distribution/schedules",
            "/content/selection-journal?kind=external",
        ):
            result = await client.get("/api/v1" + resource)
            assert result.status_code == (403 if role == "operator" else 200), result.text
        installed = await client.get("/api/v1/settings/installation")
        if role == "administrator":
            assert installed.status_code == 200 and not installed.json()["editable"]
        else:
            assert installed.status_code == 403
        for path in ("/channels", "/channels/adapter-requests", "/content/media-plan/platforms"):
            response = await client.get(f"/api/v1{path}")
            assert response.status_code == (403 if role == "operator" else 200)

    content = {"language": "ru", "title": "Проверка ролей", "text": "Черновик редактора."}
    forbidden = await client.post("/api/v1/content", headers=csrf(client), json=content)
    assert forbidden.status_code == 403
    await login(client, "editor", _AUTHOR_PASSWORD)
    created = await client.post("/api/v1/content", headers=csrf(client), json=content)
    assert created.status_code == 201, created.text
    await login(client, "operator", _AUTHOR_PASSWORD)
    restricted = await client.post(
        "/api/v1/sources/external/preview",
        headers=csrf(client),
        json={"url": "https://t.me/mql5ru"},
    )
    assert restricted.status_code == 403
    draft = created.json()
    assert draft["can_edit"]
    review_path = f"/api/v1/content/{draft['id']}/review"
    review = (await client.get(review_path)).json()
    rejected = await client.post(
        review_path,
        headers=csrf(client),
        json={
            "expected_version": review["version"],
            "expected_review_token": review["review_token"],
            "decision": "accepted",
        },
    )
    assert rejected.status_code == 403

    await login(client, "editor", _AUTHOR_PASSWORD)
    await _approve_texts(client, database_sessions, draft["id"])
    approval_path = f"/api/v1/approvals/{draft['id']}"
    preview = (await client.get(approval_path)).json()
    approval = {"expected_preview_token": preview["preview_token"]}

    await login(client, "operator", _AUTHOR_PASSWORD)
    assert (
        await client.post(approval_path, headers=csrf(client), json=approval)
    ).status_code == 403
    await login(client, "administrator", _AUTHOR_PASSWORD)
    shown = (await client.get(f"/api/v1/content/{draft['id']}")).json()
    assert shown["id"] == draft["id"] and shown["can_edit"]
    approved = await client.post(approval_path, headers=csrf(client), json=approval)
    assert approved.status_code == 200, approved.text


async def test_operator_hands_off_draft_to_editor_without_approving(client: AsyncClient) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    operator = await client.post(
        "/api/v1/auth/actors",
        headers=csrf(client),
        json={"login": "operator", "password": _AUTHOR_PASSWORD, "roles": ["operator"]},
    )
    assert operator.status_code == 201, operator.text
    await login(client, "operator", _AUTHOR_PASSWORD)
    material = {
        "url": "https://research.test/liquidity",
        "language": "ru",
        "text": "Обзор методов анализа ликвидности.",
        "published_at": utc_now().isoformat(),
    }
    created = await client.post("/api/v1/content/external", headers=csrf(client), json=material)
    assert created.status_code == 201, created.text
    draft = created.json()
    assert draft["can_edit"]
    path = f"/api/v1/content/{draft['id']}"
    claim = await client.put(
        path + "/review-session", headers=csrf(client), json={"workspace_id": str(uuid4())}
    )
    assert claim.status_code == 200 and claim.json()["acquired"]
    result = await client.put(
        path + "/editor-review-request", params={"version": draft["version"]}, headers=csrf(client)
    )
    assert result.status_code == 200, result.text
    assert result.json()["editor_requested_at"] and not result.json()["can_edit"]
    changed = {"version": draft["version"], "language": "ru", "text": "Текст после разбора."}
    denied = await client.patch(path, headers=csrf(client), json=changed)
    assert denied.status_code == 403
    review = (await client.get(path + "/review")).json()
    assert review["original_decision"] is None

    await login(client, "owner", _OWNER_PASSWORD)
    card = await client.put(
        path + "/review-session", headers=csrf(client), json={"workspace_id": str(uuid4())}
    )
    assert card.status_code == 200 and card.json()["acquired"]
    edited = await client.patch(path, headers=csrf(client), json=changed)
    assert edited.status_code == 200, edited.text


async def test_operator_opens_languages_in_settings(client: AsyncClient) -> None:
    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    result = await client.post(
        "/api/v1/auth/actors",
        headers=csrf(client),
        json={"login": "operator", "password": _AUTHOR_PASSWORD, "roles": ["operator"]},
    )
    assert result.status_code == 201
    await login(client, "operator", _AUTHOR_PASSWORD)
    response = await client.get("/manage/settings")
    assert response.status_code == 200
    assert 'href="/manage/settings/languages" aria-current="page"' in response.text
    for tab in ("installation", "users", "platforms", "adapter-requests"):
        assert f'href="/manage/settings/{tab}"' not in response.text
        assert (await client.get(f"/manage/settings/{tab}")).status_code == 403
    assert (await client.get("/api/v1/settings/installation")).status_code == 403
