import pytest
from httpx import AsyncClient
from test_security_api import _AUTHOR_PASSWORD, _OWNER_PASSWORD, create_owner, csrf, login
from test_security_api import client as client
from test_security_api import web_app as web_app

pytestmark = pytest.mark.postgres


async def test_report_panel_uses_authenticated_report_api(client: AsyncClient) -> None:
    anonymous = await client.get("/manage/reports")
    assert anonymous.status_code == 303
    assert anonymous.headers["location"] == "/manage/login?section=reports"
    assert (await client.get("/api/v1/analytics/reports")).status_code == 401

    await create_owner(client)
    await login(client, "owner", _OWNER_PASSWORD)
    page = await client.get("/manage/reports")
    assert page.status_code == 200
    assert 'href="/manage/reports" aria-current="page"' in page.text
    assert 'data-page="reports"' in page.text
    assert 'name="period"' in page.text
    assert 'name="group_by"' in page.text
    assert 'name="on" type="date"' in page.text
    assert "История публикаций" in page.text
    assert page.headers["cache-control"] == "no-store"

    entrypoint = await client.get("/manage/assets/manage.js")
    assert entrypoint.status_code == 200 and 'from "./reports.js"' in entrypoint.text
    module = await client.get("/manage/assets/reports.js")
    assert module.status_code == 200 and "Недоступно" in module.text
    assert module.headers["content-type"].startswith("text/javascript")
    assert (await client.get("/manage/assets/unknown.js")).status_code == 404
    assert (await client.get("/manage/assets/..%2Ftemplates%2Flogin.html")).status_code == 404

    for role in ("editor", "author"):
        created = await client.post(
            "/api/v1/auth/actors",
            headers=csrf(client),
            json={"login": role, "password": _AUTHOR_PASSWORD, "roles": [role]},
        )
        assert created.status_code == 201, created.text

    await login(client, "editor", _AUTHOR_PASSWORD)
    assert (await client.get("/manage/reports")).status_code == 200
    report = await client.get("/api/v1/analytics/reports?period=month&group_by=language")
    assert report.status_code == 200, report.text
    assert report.json()["period"] == "month" and report.json()["group_by"] == "language"
    assert report.json()["groups"] == []
    assert (await client.get("/api/v1/analytics/publications")).json() == []

    await login(client, "author", _AUTHOR_PASSWORD)
    forbidden = await client.get("/manage/reports")
    assert forbidden.status_code == 403 and 'href="/manage/reports"' not in forbidden.text
    assert (await client.get("/api/v1/analytics/reports")).status_code == 403
