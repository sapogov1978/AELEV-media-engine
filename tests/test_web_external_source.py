from typing import Any

import pytest
from httpx import AsyncClient
from test_editorial_selection import selection_client as selection_client
from test_external_preparation import channel as channel
from test_web_own_release import _editor_page, pw


@pytest.mark.postgres
@pytest.mark.usefixtures("channel")
async def test_confirm_analysis_in_external_source_preview(selection_client: AsyncClient) -> None:
    path = "/api/v1/sources/external"
    async with _editor_page(selection_client) as page:
        await page.goto(str(selection_client.base_url).rstrip("/") + "/manage/external-sources")
        await page.get_by_text("Добавить источник", exact=True).click()
        form = page.locator("#add-source")
        address = form.locator("[name=url]")
        await address.fill("@mql5ru")
        await form.get_by_text("Проверить").click()
        model = form.get_by_label("Передавать текст модели")
        store = form.get_by_label("Хранить текст")
        await pw.expect(model).to_be_disabled()
        await pw.expect(store).not_to_be_checked()
        await store.check()
        await model.check()
        await store.uncheck()
        await pw.expect(model).not_to_be_checked()
        await pw.expect(model).to_be_disabled()
        await store.check()
        await model.check()
        await address.fill("mql5ru")
        await pw.expect(model).to_have_count(0)
        await form.get_by_text("Проверить").click()
        await pw.expect(store).not_to_be_checked()
        await store.check()
        await model.check()
        await form.get_by_label("Включить опрос после добавления").check()
        submit = form.get_by_text("Добавить", exact=True)

        async def cancel(dialog: Any) -> None:
            assert "поставщику модели" in dialog.message
            await dialog.dismiss()

        page.once("dialog", cancel)
        await submit.click()
        await pw.expect(submit).to_be_enabled()
        assert (await selection_client.get(path)).json() == []
        page.once("dialog", lambda dialog: dialog.accept())
        await submit.click()
        await pw.expect(page.get_by_text("Опрос включён.", exact=False)).to_be_visible()
    [source] = (await selection_client.get(path)).json()
    assert source["enabled"]
    diagnostics = (await selection_client.get(f"{path}/{source['id']}/diagnostics")).json()
    assert set(diagnostics["permissions"]) == {"store", "model"}
