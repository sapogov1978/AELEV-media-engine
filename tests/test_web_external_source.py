import pytest
from httpx import AsyncClient
from test_editorial_selection import selection_client as selection_client
from test_external_preparation import channel as channel
from test_web_own_release import _editor_page, pw


@pytest.mark.postgres
@pytest.mark.usefixtures("channel")
async def test_add_external_source_without_permission_prompts(
    selection_client: AsyncClient,
) -> None:
    path = "/api/v1/sources/external"
    async with _editor_page(selection_client) as page:
        await page.goto(str(selection_client.base_url).rstrip("/") + "/manage/external-sources")
        await page.get_by_text("Добавить источник", exact=True).click()
        form = page.locator("#add-source")
        address = form.locator("[name=url]")
        await address.fill("@mql5ru")
        await form.get_by_text("Проверить").click()
        submit = form.get_by_text("Добавить", exact=True)
        await pw.expect(submit).to_be_visible()
        await pw.expect(form.get_by_role("checkbox")).to_have_count(0)
        assert (await selection_client.get(path)).json() == []
        await address.fill("mql5ru")
        await pw.expect(submit).to_have_count(0)
        await form.get_by_text("Проверить").click()
        await pw.expect(submit).to_be_visible()
        await pw.expect(form.locator('input[type="checkbox"]')).to_have_count(0)
        # Chromium автоматически отклоняет диалоги без обработчика.
        await submit.click()
        await pw.expect(page.get_by_text("Опрос включён.", exact=False)).to_be_visible()
    [source] = (await selection_client.get(path)).json()
    assert source["enabled"]
    diagnostics = (await selection_client.get(f"{path}/{source['id']}/diagnostics")).json()
    assert set(diagnostics["permissions"]) == {"view", "store", "model"}
