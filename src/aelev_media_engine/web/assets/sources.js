import { stamp, jobMessage } from "./inspection.js";
import { pageList } from "./pagination.js";
import {
  api, bindForm, button, can, chip, element, externalLink, form, label, records, showStatus, submitButton,
} from "./ui.js";

function permissionFields(permissions = []) {
  const group = element("fieldset", undefined, { className: "stack" });
  group.append(element("legend", "Разрешения источника"));
  function permission(key, title) {
    const field = element("input", undefined, { type: "checkbox", name: key, checked: permissions.includes(key) });
    group.append(label(title, field));
    return field;
  }
  const view = permission("view", "Показывать содержимое редакции");
  const store = permission("store", "Хранить текст");
  const model = permission("model", "Передавать текст модели");
  function sync() {
    if (!store.checked) model.checked = false;
    model.disabled = !store.checked;
  }
  store.addEventListener("change", sync);
  if (!model.checked || store.checked) sync();
  group.append(element("p", "Для отбора и подготовки черновиков разрешите хранить тексты и передавать их поставщику модели. Разрешения действуют для новых записей."));
  return { group, view, store, model };
}

function showPreview(panel, preview) {
  panel.replaceChildren(element("strong", preview.display_name), externalLink(preview.url));
  if (preview.description) panel.append(element("p", preview.description));
  if (!preview.publicly_readable) {
    panel.append(element("p", "Публичный предпросмотр недоступен. Источник можно сохранить выключенным."));
  }
  panel.hidden = false;
}

export async function mountSources(section) {
  const path = `/sources/${section}`;
  const external = section === "external";
  const editable = can("manage_sources");
  const sources = pageList({
    title: external ? "Внешние источники" : "Внутренние источники",
    path, render: (rows) => rows.map(sourceCard), empty: "Источников пока нет.",
  });
  records().replaceChildren(sources.root);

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
    const removalNotice = element("p", undefined, { className: "inline-error", hidden: true });
    removalNotice.setAttribute("role", "alert");
    const url = element("input", undefined, {
      name: "url", type: external ? "text" : "url", value: source.url, maxLength: 2048, required: true,
    });
    const buttons = element("div", undefined, { className: "actions" });
    buttons.append(
      submitButton("Сохранить адрес"),
      button(source.enabled ? "Выключить" : "Включить", async () => {
        await api(`${sourcePath}/enabled`, "PUT", { enabled: !source.enabled });
        await sources.load();
        showStatus(source.enabled ? "Источник выключен." : "Источник включён.");
      }),
      button("Удалить", async () => {
        removalNotice.hidden = true;
        try {
          const preview = await api(sourcePath + "/removal");
          if (preview.unconfirmed) throw new Error(preview.message);
          if (!window.confirm(preview.message)) return;
          await api(sourcePath + "?" + new URLSearchParams({ confirmation: preview.confirmation }), "DELETE");
        } catch (error) {
          removalNotice.textContent = error.message;
          removalNotice.hidden = false;
          return;
        }
        await sources.load();
        showStatus("Источник удалён.");
      }, "quiet danger"),
    );
    editor.append(label("Обновить адрес", url), buttons, removalNotice);
    bindForm(editor, async () => {
      await api(sourcePath, "PATCH", { url: url.value.trim() });
      await sources.load();
      showStatus("Адрес обновлён.");
    });
    card.append(editor, sourceDiagnostics(sourcePath, source.display_name));
    return card;
  }

  const addForm = document.querySelector("#add-source");
  if (!addForm) return sources.load();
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
      showPreview(previewPanel, preview);
      const policy = permissionFields();
      const enabled = element("input", undefined, { type: "checkbox", disabled: !preview.publicly_readable });
      previewPanel.append(policy.group, label("Включить опрос после добавления", enabled));
      checked = { input, url: preview.url, policy, enabled };
      submit.textContent = "Добавить";
      return;
    }
    const body = { url: external ? checked.url : input };
    if (external) {
      const { view, store, model } = checked.policy;
      if (model.checked && !window.confirm("Разрешить передачу новых текстов из «" + body.url +
          "» поставщику модели для отбора и подготовки черновиков?")) return;
      Object.assign(body, { view: view.checked, store: store.checked, model: model.checked, enabled: checked.enabled.checked });
    }
    const saved = await api(path, "POST", body);
    node.reset();
    if (external) clearPreview();
    node.closest("details").open = false;
    await sources.load();
    const subject = external ? "Источник" : "Репозиторий";
    const state = external ? (saved.enabled ? " Опрос включён." : " Опрос выключен.") : "";
    showStatus(`${subject} «${saved.display_name}» добавлен.` + state);
  });
  await sources.load();
}

function sourceDiagnostics(path, name) {
  const pane = element("div", undefined, { className: "stack" });
  async function load() {
    const data = await api(path + "/diagnostics");
    const access = { unverified: "Нет подтверждения", public: "Открытый доступ", authorized: "Доступ по учётной записи",
      revoked: "Доступ отозван", editor_provided: "Добавлено редактором" };
    const state = { candidate: "Ожидает подключения", active: "Включён", paused: "Выключен", archived: "В архиве" };
    const summary = element("section", undefined, { className: "stack" });
    summary.append(element("h3", "Состояние источника"),
      element("p", [data.adapter, state[data.status], access[data.access]].join(" · ")),
      element("p", "Последнее чтение · " + stamp(data.last_read_at)),
      element("p", "Последняя запись · " + stamp(data.latest_at)),
      element("p", "Подготовлено записей " + data.prepared + " из " + data.revisions));
    if (data.status === "active" && !(data.permissions.includes("model") && data.permissions.includes("store"))) {
      summary.append(element("p", "Автоматический отбор выключен. Разрешите хранение и передачу текста модели для новых записей."));
    }
    if (data.initial_completed_at) summary.append(element("p", "Начальный импорт завершён · " + stamp(data.initial_completed_at)));
    if (data.poll_state) summary.append(element("p", "Последний опрос · " + jobMessage(data.poll_state, data.error)));
    if (data.retry_at) summary.append(element("p", "Следующая попытка доступна с " + stamp(data.retry_at)));
    const editor = form();
    const { group, view, store, model } = permissionFields(data.permissions);
    editor.append(group);
    const interval = element("input", undefined, {
      name: "interval", type: "number", min: 1, max: 2147483647, step: 1,
      value: data.poll_interval_seconds ?? "", placeholder: String(data.default_interval_seconds || ""),
    });
    if (data.default_interval_seconds) {
      editor.append(label("Интервал опроса в секундах", interval),
        element("small", "Пустое поле возвращает интервал адаптера · " + data.default_interval_seconds + " с."));
    } else editor.append(element("p", "Для этого подключения нет периодического опроса."));
    const controls = element("div", undefined, { className: "actions" });
    controls.append(submitButton("Сохранить разрешения"), button("Обновить состояние", load));
    const notice = element("p", undefined, { hidden: true });
    notice.setAttribute("role", "status");
    editor.append(controls, notice);
    bindForm(editor, async () => {
      if (model.checked && !data.permissions.includes("model") &&
          !window.confirm("Разрешить передачу текста из «" + name + "» поставщику модели для отбора и подготовки черновиков?")) return;
      try {
        const result = await api(path + "/permissions", "PUT", {
          expected_version: data.version, view: view.checked, store: store.checked, model: model.checked,
          poll_interval_seconds: interval.value ? Number(interval.value) : null,
        });
        data.version = result.version;
        data.permissions = result.permissions;
        notice.className = "";
        notice.textContent = "Разрешения сохранены.";
      } catch (error) {
        notice.className = "inline-error";
        notice.textContent = error.message;
      }
      notice.hidden = false;
    });
    pane.replaceChildren(summary, editor);
  }
  pane.append(button("Разрешения и диагностика", load));
  return pane;
}
