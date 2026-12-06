import {
  api, bindForm, button, can, chip, element, externalLink, form, label, records, showStatus, submitButton,
} from "./ui.js";

const PAGE_SIZE = 30;

function showPreview(panel, preview) {
  panel.replaceChildren(element("strong", preview.display_name), externalLink(preview.url));
  if (preview.description) panel.append(element("p", preview.description));
  if (preview.latest_post_url) {
    const post = externalLink(preview.latest_post_url);
    post.textContent = preview.latest_post_at
      ? `Последняя публикация · ${new Date(preview.latest_post_at).toLocaleDateString("ru")}`
      : "Последняя публикация";
    panel.append(post);
  }
  if (!preview.publicly_readable) {
    panel.append(element("p", "Публичный предпросмотр недоступен. Источник можно сохранить выключенным."));
  }
  panel.hidden = false;
}

export async function mountSources(section) {
  const path = `/sources/${section}`;
  const external = section === "external";
  const editable = can("manage_sources");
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
    const card = element(editable ? "details" : "article", undefined, { className: "card" });
    const header = element(editable ? "summary" : "div", source.display_name, { className: "source-summary" });
    header.append(
      " ", externalLink(source.url),
      " ", chip(source.enabled ? "Включён" : "Выключен", source.enabled),
    );
    card.append(header);
    if (!editable) return card;

    const editor = form();
    const url = element("input", undefined, {
      name: "url", type: external ? "text" : "url", value: source.url, maxLength: 2048, required: true,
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
    card.append(editor);
    return card;
  }

  const addForm = document.querySelector("#add-source");
  if (!addForm) return refresh();
  const address = addForm.elements.namedItem("url");
  const previewPanel = addForm.querySelector("#source-preview");
  const submit = addForm.querySelector("button[type=submit]");
  let checked = null;

  function clearPreview() {
    checked = null;
    previewPanel.hidden = true;
    previewPanel.replaceChildren();
    submit.textContent = "Проверить";
  }

  if (external) address.addEventListener("input", clearPreview);
  bindForm(addForm, async (node) => {
    const input = address.value.trim();
    if (external && checked?.input !== input) {
      const preview = await api(`${path}/preview`, "POST", { url: input });
      if (address.value.trim() !== input) return;
      checked = { input, url: preview.url };
      showPreview(previewPanel, preview);
      submit.textContent = "Добавить";
      return;
    }
    const saved = await api(path, "POST", { url: external ? checked.url : input });
    node.reset();
    if (external) clearPreview();
    node.closest("details").open = false;
    offset = 0;
    await refresh();
    const subject = external ? "Источник" : "Репозиторий";
    showStatus(`${subject} «${saved.display_name}» добавлен.`);
  });
  await refresh();
}
