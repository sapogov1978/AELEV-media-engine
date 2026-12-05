import {
  api, bindForm, button, chip, element, externalLink, form, label, records, showStatus, submitButton,
} from "./ui.js";

const PAGE_SIZE = 30;

export async function mountSources(section) {
  const path = `/sources/${section}`;
  let offset = 0;

  async function refresh() {
    const sources = await api(`${path}?limit=${PAGE_SIZE}&offset=${offset}`);
    const rows = sources.map(sourceCard);
    if (!rows.length) rows.push(element("p", "Источников пока нет.", { className: "empty" }));
    const pages = element("div", undefined, { className: "actions" });
    if (offset > 0) {
      pages.append(button("Предыдущая страница", async () => {
        offset -= PAGE_SIZE;
        await refresh();
      }));
    }
    if (sources.length === PAGE_SIZE) {
      pages.append(button("Следующая страница", async () => {
        offset += PAGE_SIZE;
        await refresh();
      }));
    }
    records().replaceChildren(...rows, pages);
  }

  function sourceCard(source) {
    const sourcePath = `${path}/${encodeURIComponent(source.id)}`;
    const card = element("article", undefined, { className: "card stack" });
    const header = element("div", undefined, { className: "actions" });
    header.append(
      externalLink(source.url),
      chip(source.enabled ? "Включён" : "Выключен", source.enabled),
    );
    const editor = form();
    const url = element("input", undefined, {
      name: "url", type: "url", value: source.url, maxLength: 2048, required: true,
    });
    const buttons = element("div", undefined, { className: "actions" });
    buttons.append(
      submitButton("Сохранить адрес"),
      button(source.enabled ? "Выключить" : "Включить", async () => {
        await api(`${sourcePath}/enabled`, "PUT", { enabled: !source.enabled });
        await refresh();
        showStatus(source.enabled ? "Источник выключен." : "Источник включён.");
      }),
      button("Удалить", async () => {
        if (!window.confirm("Удалить источник из списка?")) return;
        await api(sourcePath, "DELETE");
        await refresh();
        showStatus("Источник удалён.");
      }, "quiet danger"),
    );
    editor.append(label("Обновить адрес", url), buttons);
    bindForm(editor, async () => {
      await api(sourcePath, "PATCH", { url: url.value.trim() });
      await refresh();
      showStatus("Адрес обновлён.");
    });
    card.append(header, editor);
    return card;
  }

  bindForm(document.querySelector("#add-source"), async (node) => {
    const fields = new FormData(node);
    await api(path, "POST", { url: String(fields.get("url")).trim() });
    node.reset();
    offset = 0;
    await refresh();
    showStatus("Источник добавлен.");
  });
  await refresh();
}
