import { action, api, bindForm, element, records, showStatus } from "./ui.js";

function saveTag(path, method, body) {
  return api(path, method, body, {}, { keepalive: true });
}

function saveOnChange(field, save) {
  async function commit(allowRemoval = false) {
    if (field.readOnly) return;
    const previous = field.defaultValue;
    const name = field.value.trim();
    if (name === previous || (!name && !allowRemoval)) {
      field.value = previous;
      field.removeAttribute("aria-invalid");
      return;
    }

    field.readOnly = true;
    field.removeAttribute("aria-invalid");
    await action(null, async () => {
      try {
        await save(name, previous);
      } catch (error) {
        field.setAttribute("aria-invalid", "true");
        throw error;
      }
    });
    field.readOnly = false;
  }

  field.addEventListener("blur", () => void commit());
  field.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing) return;
    event.preventDefault();
    void commit(true);
  });
}

function tagField(tag) {
  const path = `/tags/${encodeURIComponent(tag.id)}`;
  const field = element("input", undefined, {
    type: "text", defaultValue: tag.name, maxLength: 65, autocomplete: "off", spellcheck: false,
  });
  field.setAttribute("aria-label", tag.name);
  field.setAttribute("aria-describedby", "tag-help");
  saveOnChange(field, async (name, previous) => {
    if (!name) {
      await saveTag(`${path}?expected_name=${encodeURIComponent(previous)}`, "DELETE");
      field.remove();
      showStatus(`Хештег ${previous} удалён.`);
      return;
    }
    const saved = await saveTag(path, "PATCH", { name, expected_name: previous });
    field.defaultValue = saved.name;
    field.value = saved.name;
    field.setAttribute("aria-label", saved.name);
    showStatus(`Хештег ${saved.name} сохранён.`);
  });
  return field;
}

export async function mountTags() {
  const tags = await api("/tags");
  const addTag = document.querySelector("#add-tag");
  const area = records();
  if (!addTag) {
    const items = tags.map((tag) => element("p", tag.name, { className: "card" }));
    area.replaceChildren(...(items.length ? items : [element("p", "Тегов пока нет.", { className: "empty" })]));
    return;
  }

  const fields = element("div", undefined, { className: "tag-fields" });
  fields.append(...tags.map(tagField));
  area.replaceChildren(fields);
  bindForm(addTag, async (node) => {
    const field = node.elements.namedItem("name");
    const name = field.value;
    const added = await saveTag("/tags", "POST", { name });
    fields.append(tagField(added));
    if (field.value === name) node.reset();
    showStatus(`Хештег ${added.name} добавлен.`);
  });
}
