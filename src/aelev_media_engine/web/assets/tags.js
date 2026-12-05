import {
  api, bindForm, button, element, form, label, records, showStatus, submitButton,
} from "./ui.js";

function tagCard(tag) {
  const path = `/tags/${encodeURIComponent(tag.id)}`;
  const card = element("details", undefined, { className: "card" });
  const editor = form();
  const name = element("input", undefined, {
    name: "name", value: tag.name, maxLength: 65, required: true,
  });
  const actions = element("div", undefined, { className: "actions" });
  actions.append(submitButton("Сохранить"), button("Удалить", async () => {
    if (!window.confirm(`Удалить тег ${tag.name}?`)) return;
    await api(path, "DELETE");
    await refresh();
    showStatus("Тег удалён.");
  }, "danger"));
  editor.append(label("Хештег", name), actions);
  bindForm(editor, async () => {
    await api(path, "PATCH", { name: name.value });
    await refresh();
    showStatus("Тег сохранён.");
  });
  card.append(element("summary", tag.name), editor);
  return card;
}

async function refresh() {
  const tags = await api("/tags");
  if (!tags.length) {
    records().replaceChildren(element("p", "Тегов пока нет.", { className: "empty" }));
    return;
  }
  records().replaceChildren(...tags.map(tagCard));
}

export async function mountTags() {
  bindForm(document.querySelector("#add-tag"), async (node) => {
    const fields = new FormData(node);
    await api("/tags", "POST", { name: fields.get("name") });
    node.reset();
    await refresh();
    showStatus("Тег добавлен.");
  });
  await refresh();
}
