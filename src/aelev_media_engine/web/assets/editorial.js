import { action, api, bindForm, button, can, element, externalLink, form, label, languageName, records, showStatus, submitButton, telegramHeaders } from "./ui.js";
import { editorialInstant, timeText } from "./distribution.js";

const kinds = { own: "Свой пост", external: "Внешний материал", development: "Новость разработки" };
const reviewStates = {
  missing: "Текст готовится", stale: "Требуется новый перевод", pending: "Проверяем факты",
  optional: "Проверка по запросу", passed: "Факты проверены", warning: "Есть замечания",
  failed: "Требуется правка",
};
const findingLabels = { passed: "Подтверждено", warning: "Не подтверждено", failed: "Опровергнуто" };
const reportLabels = { passed: "Проверка завершена", warning: "Есть замечания", failed: "Требуется правка" };
const forwardStates = {
  queued: "В очереди", preparing: "Готовим комментарий", ready: "Комментарий готов",
  blocked: "Обработка источника ограничена", unavailable: "Оригинал недоступен",
  article_unavailable: "Статья недоступна", needs_editor: "Нужен комментарий редактора",
  failed: "Подготовка не завершилась", expired: "Срок актуальности истёк",
  missing_link: "Нужна ссылка на оригинал", awaiting_comment: "Ждёт комментария",
};
const sourceGroups = {
  internal: "Посты из внутренних источников", external: "Посты из внешних источников",
};
const blockers = {
  choose_destinations: "Ждёт выбора площадок.",
  unavailable_platforms: "Ждёт доступных площадок.", duplicate_destinations: "Выберите разные аккаунты.",
  review_pending: "Ждёт согласования текстов.", expired: "Срок публикации прошёл.",
  source_unavailable: "Источник недоступен.", automatic_route_unavailable: "Ждёт автоматического маршрута.",
};
const PAGE = 12;
const recordPlural = new Intl.PluralRules("ru");
const MAX_DRAFT_TAGS = 5;
const field = (node, name) => String(new FormData(node).get(name) ?? "").trim();
const fieldInput = (name, value = "", settings = {}) => element("input", undefined, { name, value, ...settings });

function select(name, options, value, settings = {}) {
  const node = element("select", undefined, { name, ...settings });
  for (const [key, title] of Object.entries(options)) {
    node.append(element("option", title, { value: key }));
  }
  node.value = value;
  return node;
}

function card(title) {
  const section = element("section", undefined, { className: "card stack" });
  section.append(element("h2", title));
  return section;
}

function postColumn(title, id, content) {
  const panel = element("section", undefined, { className: "editorial-column", id });
  const heading = element("h2", title, { id: `${id}-title` });
  panel.setAttribute("aria-labelledby", heading.id);
  panel.append(heading, content);
  return panel;
}

function actions(...controls) {
  const row = element("div", undefined, { className: "editorial-actions" });
  row.append(...controls);
  return row;
}

function copy(text) {
  return element("p", text, { className: "editorial-copy" });
}

function disclosure(title, content) {
  const node = element("details", undefined, { className: "card stack" });
  node.append(element("summary", title), content);
  return node;
}

function choiceForm(title, controls, submit, change) {
  const node = form();
  node.append(...controls, actions(submitButton(submit)));
  bindForm(node, change);
  return title ? disclosure(title, node) : node;
}

function tagForm(items, selected, save) {
  const node = form();
  const section = disclosure("Хештеги", node);
  const counter = element("span", "", { className: "chip" });
  section.querySelector("summary").append(counter);
  const error = element("p", "", { className: "status", role: "alert", hidden: true });
  error.dataset.error = "true";
  node.append(error);
  for (const { name } of items) {
    node.append(label(name, fieldInput("tag", name, {
      type: "checkbox", checked: selected.includes(name),
    })));
  }
  node.append(actions(submitButton("Сохранить теги")));

  function showError(message) {
    section.open = true;
    error.textContent = message;
    error.hidden = false;
    error.scrollIntoView({ block: "center" });
  }

  function updateSelection() {
    const boxes = [...node.querySelectorAll('input[name="tag"]')];
    const chosen = boxes.filter((box) => box.checked);
    for (const box of boxes) box.disabled = !box.checked && chosen.length >= MAX_DRAFT_TAGS;
    counter.textContent = `${chosen.length} из ${MAX_DRAFT_TAGS}`;
    if (chosen.length > MAX_DRAFT_TAGS) {
      showError(`Можно выбрать не более ${MAX_DRAFT_TAGS} хештегов. Снимите лишние отметки.`);
      return null;
    }
    error.hidden = true;
    error.textContent = "";
    return chosen.map((box) => box.value);
  }

  node.addEventListener("change", updateSelection);
  updateSelection();
  bindForm(node, async () => {
    const tags = updateSelection();
    if (!tags) return;
    if (tags.length === 1) {
      showError("Выберите ещё один хештег или снимите отметку.");
      return;
    }
    try {
      await save(tags);
    } catch (cause) {
      showError(cause.message || "Не удалось сохранить хештеги.");
    }
  });
  return section;
}

function textForm(title, submit, profile, onSave, original = {}, extra = []) {
  const node = form();
  const language = original.language
    ? fieldInput("language", original.language, { type: "hidden" })
    : label("Язык текста", select("language", Object.fromEntries(profile.languages.map((tag) =>
      [tag, languageName(tag)])), profile.primary_language, { required: true }));
  node.append(
    language,
    label("Заголовок", fieldInput("title", original.title || "", { maxLength: 300 })),
    label("Текст", element("textarea", undefined, {
      name: "text", value: original.text || "", required: true, maxLength: 100000,
      className: "editorial-text",
    })),
    ...extra,
    actions(submitButton(submit)),
  );
  let last, requestKey, saving = false;
  bindForm(node, async (current, submitter) => {
    if (saving) return;
    const data = {
      language: field(current, "language"), title: field(current, "title") || null,
      text: field(current, "text"),
    };
    const identity = JSON.stringify(data);
    if (identity !== last) {
      requestKey = crypto.randomUUID();
      last = identity;
    }
    saving = true;
    try {
      await onSave(data, current, requestKey, submitter);
    } finally {
      saving = false;
    }
  });
  if (title) return disclosure(title, node);
  node.classList.add("card");
  return node;
}

function pagination(title, page, last, total, go) {
  const nav = element("nav", undefined, { className: "post-pagination" });
  nav.setAttribute("aria-label", title);
  const unit = { one: "запись", few: "записи", many: "записей" }[recordPlural.select(total)];
  const status = element("span", `Страница ${page} из ${last} · ${total} ${unit}`, { role: "status" });
  const numbers = element("div", undefined, { className: "post-page-numbers" });

  function control(text, number) {
    const node = button(text, () => go(number));
    node.disabled = number < 1 || number > last || number === page;
    if (number === page) node.setAttribute("aria-current", "page");
    return node;
  }

  const start = last <= 7 ? 2 : Math.max(2, Math.min(page - 1, last - 3));
  const end = last <= 7 ? last - 1 : start + 2;
  numbers.append(control("1", 1));
  if (start > 2) numbers.append("…");
  for (let number = start; number <= end; number++) numbers.append(control(String(number), number));
  if (end < last - 1) numbers.append("…");
  if (last > 1) numbers.append(control(String(last), last));
  nav.append(status, control("Назад", page - 1), numbers, control("Вперёд", page + 1));
  return nav;
}

function pageList({ title, key, pages = new Map(), path, params = {}, render, empty, active, onPage }) {
  const root = element("div", undefined, { className: "post-list", tabIndex: -1 });
  const query = new URLSearchParams(params).toString();
  let request = 0;

  async function load(number, focus = false) {
    const current = ++request;
    const saved = pages.get(key);
    const page = number ?? (saved?.query === query ? saved.page : 1);
    const args = new URLSearchParams(query);
    args.set("limit", PAGE);
    args.set("offset", (page - 1) * PAGE);
    args.set("include_total", "true");
    const { result, total } = await api(`${path}?${args}`, "GET", undefined, {}, { withTotal: true });
    if (current !== request || !active()) return;
    const last = Math.max(1, Math.ceil(total / PAGE));
    // После удаления или перемещения поста последняя страница может исчезнуть.
    if (page > last && total) return load(last, focus);
    const selected = Math.min(page, last);
    const rows = render(result);
    root.setAttribute("aria-label", `${title}, страница ${selected} из ${last}`);
    root.setAttribute("role", "group");
    pages.set(key, { page: selected, query });
    root.replaceChildren(...rows);
    if (!rows.length && empty) root.append(copy(empty));
    if (total > 0) {
      root.append(pagination(title, selected, last, total, (next) => load(next, true)));
    }
    if (focus) {
      root.focus({ preventScroll: true });
      root.scrollIntoView({ block: "start" });
      onPage?.();
    }
  }
  return { root, load };
}

function editHistory(draftPath, pages, active) {
  const area = card("История правок");
  const history = pageList({
    title: "История правок", key: draftPath, path: `${draftPath}/edit-history`, pages, active,
    empty: "Записей пока нет.",
    render(rows) {
      if (!rows.length) return [];
      const list = element("ul", undefined, { className: "editorial-edit-history" });
      for (const row of rows) {
        const item = element("li");
        item.append(element("time", timeText(row.created_at), { dateTime: row.created_at }), ` · ${row.login}`);
        list.append(item);
      }
      return [list];
    },
  });
  history.root.setAttribute("aria-live", "polite");
  history.root.append(copy("Загружаем историю…"));
  area.append(history.root);
  void history.load().catch(() => {
    history.root.replaceChildren(copy("Не удалось загрузить историю правок."), actions(
      button("Повторить", () => history.load()),
    ));
  });
  return area;
}

function focusPostSection(section) {
  const heading = document.querySelector(`#post-${section} > h2`);
  if (!heading) return;
  heading.tabIndex = -1;
  heading.focus({ preventScroll: true });
  heading.scrollIntoView({ block: "start" });
}

function photoPicker(caption, required = false) {
  const input = fieldInput("image", "", { type: "file", accept: "image/png,image/jpeg", required });
  const preview = element("div", undefined, { hidden: true });
  input.addEventListener("change", () => {
    preview.replaceChildren();
    const file = input.files[0];
    preview.hidden = !file;
    if (!file) return;
    if (file.size > 5 * 1024 * 1024 || !["image/jpeg", "image/png"].includes(file.type)) {
      preview.append(copy("Выберите изображение PNG или JPEG до 5 МиБ."));
      return;
    }
    const photo = element("img", undefined, { alt: "Выбранное фото", className: "editorial-media" });
    const url = URL.createObjectURL(file);
    photo.onload = () => URL.revokeObjectURL(url);
    photo.onerror = () => {
      URL.revokeObjectURL(url);
      photo.replaceWith(copy("Не удалось показать файл. Проверьте изображение."));
    };
    preview.append(photo);
    photo.src = url;
  });
  return { input, controls: [label(caption, input), preview] };
}

function image(draft) {
  if (!draft.image) return null;
  const allowed = new URL(draft.image.url, location.origin);
  if (allowed.origin !== location.origin || !allowed.pathname.startsWith("/api/v1/content/")) {
    return null;
  }
  const photo = element("img", undefined, { alt: "Фото публикации", className: "editorial-media" });
  if (document.body.dataset.telegramForm) {
    fetch(allowed.href, { headers: telegramHeaders(), credentials: "omit", redirect: "error" })
      .then(async (reply) => {
        if (!reply.ok) throw new Error();
        const url = URL.createObjectURL(await reply.blob());
        photo.addEventListener("load", () => URL.revokeObjectURL(url), { once: true });
        photo.src = url;
      }).catch(() => {
        photo.alt = "Не удалось загрузить фото";
        photo.dispatchEvent(new Event("error"));
      });
  } else photo.src = allowed.href;
  return photo;
}

function addOrigin(parent, caption, address) {
  if (!address) return;
  const row = element("div", undefined, { className: "editorial-origin" });
  const link = externalLink(address);
  if (link instanceof HTMLAnchorElement) {
    const { host, pathname } = new URL(link.href);
    link.textContent = `${host}${pathname}`;
    link.title = address;
  }
  row.append(element("strong", caption), link);
  parent.append(row);
}

function draftEditor(draft, review, editable, refresh) {
  const node = form();
  const path = `/content/${encodeURIComponent(draft.id)}`;
  const localized = review.stage === "localized" && can("edit_content")
    ? Object.keys(review.languages) : [draft.language];
  const selected = select("language", Object.fromEntries(localized.map((lang) => [lang, languageName(lang)])), draft.language);
  const title = fieldInput("title", "", { maxLength: 300, readOnly: !editable });
  const text = element("textarea", undefined, {
    name: "text", required: true, maxLength: 100000, readOnly: !editable, className: "editorial-text",
  });
  const save = submitButton("Сохранить черновик");
  const preview = draft.kind === "own" && editable
    ? button("К предпросмотру", () => focusPostSection("preview")) : null;
  let language = draft.language;
  let originalTitle, originalText;
  const dirty = () => editable && (
    field(node, "title") !== originalTitle || field(node, "text") !== originalText
  );
  const updateButton = () => {
    const changed = dirty();
    save.disabled = !changed || !field(node, "text");
    if (preview) preview.disabled = changed;
  };
  function renderFields(nextLanguage) {
    language = nextLanguage;
    originalTitle = review.languages[language].title || "";
    originalText = review.languages[language].text || "";
    title.value = originalTitle;
    text.value = originalText;
    updateButton();
  }
  if (editable && localized.length > 1) {
    selected.addEventListener("change", () => {
      if (dirty() && !window.confirm("Отменить несохранённые правки?")) {
        selected.value = language;
        return;
      }
      renderFields(selected.value);
    });
    node.append(label("Язык текста", selected));
  }
  node.append(label("Заголовок", title), label("Текст", text));
  const photo = draft.kind === "own" ? null : image(draft);
  if (photo) {
    if (draft.kind === "external") photo.alt = "Фото оригинала";
    node.append(photo);
  }
  if (editable) {
    const controls = actions(save);
    if (preview) controls.append(preview);
    node.append(controls);
    node.addEventListener("input", updateButton);
    node.addEventListener("submit", (event) => {
      event.preventDefault();
      if (save.disabled || !dirty()) return;
      const newTitle = field(node, "title");
      const newText = field(node, "text");
      save.disabled = true;
      title.readOnly = text.readOnly = selected.disabled = true;
      void action(null, async () => {
        try {
          await api(path, "PATCH", {
            version: draft.version, language, title: newTitle || null, text: newText,
          });
          originalTitle = newTitle;
          originalText = newText;
          await refresh({ focus: "preview" });
        } finally {
          title.readOnly = text.readOnly = selected.disabled = false;
          updateButton();
        }
      });
    });
  } else node.addEventListener("submit", (event) => event.preventDefault());
  renderFields(draft.language);
  return { node, dirty };
}

function ownPhotoControls(draft, refresh, requireSaved) {
  const path = `/content/${encodeURIComponent(draft.id)}/image?version=${draft.version}`;
  const picker = photoPicker("Фото PNG или JPEG", true);
  const title = draft.image ? "Заменить фото" : "Добавить фото";
  const controls = [choiceForm(title, picker.controls, "Сохранить фото", async (node) => {
    requireSaved();
    await api(path, "PUT", new FormData(node));
    await refresh({ focus: "preview" });
  })];
  if (draft.image) controls.push(actions(button("Убрать фото", async () => {
    requireSaved();
    await api(path, "DELETE");
    await refresh({ focus: "preview" });
  })));
  return controls;
}

function reviewVersions(draft, review) {
  return Object.entries(review.languages).filter(([lang]) => review.stage !== "original" || lang === draft.language);
}

function factReportPanel(versions) {
  const area = card("Проверка фактов");
  area.id = "fact-report";
  for (const [lang, item] of versions) {
    if (!item.text) continue;
    if (!item.report?.presentation) {
      area.append(copy(`${languageName(lang)} · ${reviewStates[item.state]}`));
      continue;
    }
    const { verdict, findings } = item.report.presentation;
    const counts = { passed: 0, warning: 0, failed: 0 };
    for (const finding of findings) counts[finding.verdict]++;
    const group = element("section", undefined, { className: "stack" });
    group.append(element("h3", `${languageName(lang)} · ${reportLabels[verdict]}`));
    if (!findings.length) {
      group.append(copy("Проверка не дала выводов по конкретным утверждениям."));
      area.append(group);
      continue;
    }
    const totals = element("ul", undefined, { className: "fact-counts" });
    for (const [state, title] of Object.entries(findingLabels)) {
      totals.append(element("li", `${title} · ${counts[state]}`));
    }
    group.append(totals);
    for (const finding of findings) {
      const detail = element("details", undefined, { className: "fact-finding" });
      detail.append(element("summary", `${findingLabels[finding.verdict]} · ${finding.assertion}`));
      const body = element("div", undefined, { className: "stack" });
      if (finding.note) body.append(copy(finding.note));
      const sources = element("ul");
      for (const address of finding.evidence_urls) {
        let url;
        try {
          url = new URL(address);
        } catch {
          continue;
        }
        if (url.protocol !== "https:" || url.username || url.password || url.port) continue;
        const source = element("li");
        source.append(element("a", url.hostname.replace(/^www\./, ""), {
          href: url.href, target: "_blank", rel: "noopener noreferrer",
        }));
        sources.append(source);
      }
      if (sources.childElementCount) body.append(element("strong", "Источники"), sources);
      if (body.childElementCount) {
        detail.append(body);
        group.append(detail);
      } else {
        group.append(copy(`${findingLabels[finding.verdict]} · ${finding.assertion}`));
      }
    }
    area.append(group);
  }
  return area;
}

function reviewControls(draft, review, refresh, versions, canDecide, requireSaved, citationMode, queued, onArchive,
    externalPlan) {
  const original = review.stage === "original";
  const area = element("div", undefined, { className: "stack" });
  const decision = review.decision || review.original_decision;
  if (draft.archived_at) return area;
  if (decision?.decision === "rejected") area.append(copy(`На доработке. ${decision.reason}`));
  const approved = review.decision?.decision === "accepted";
  if (approved) {
    area.append(copy("Тексты согласованы."));
    if (queued) return area;
  }
  if (draft.kind === "own" && !original && !approved) {
    area.append(copy("Оригинал согласован."));
  } else if (!original && versions.some(([, item]) => ["missing", "stale"].includes(item.state))) {
    area.append(copy(externalPlan && !externalPlan.slot_at
      ? "Переводы начнутся после назначения времени выпуска."
      : "Исходный текст согласован. Ожидаются переводы."),
      actions(button("Обновить состояние", () => { requireSaved(); return refresh(); })));
  } else if (versions.some(([, item]) => item.state === "pending")) {
    area.append(actions(button("Обновить состояние", () => { requireSaved(); return refresh(); })));
  }
  if (!canDecide || (draft.author_approved && !original)) return area;
  const ready = versions.every(([, item]) => ["optional", "passed", "warning"].includes(item.state))
    && (draft.kind !== "external" || draft.material_language && draft.available_release_languages.length);
  const warning = versions.some(([, item]) => item.state === "warning");
  const node = form();
  const reason = element("textarea", undefined, { name: "reason", maxLength: 2000, required: true });
  node.hidden = true;
  node.append(label("Причина решения", reason), actions(submitButton("Сохранить"), button("Отмена", () => {
    node.hidden = true;
    reason.value = "";
  })));
  const save = async (citations, explanation) => {
    requireSaved();
    const result = await api(`/content/${encodeURIComponent(draft.id)}/review`, "POST", {
      expected_version: review.version, expected_review_token: review.review_token,
      decision: "accepted", reason: explanation,
      include_fact_citations: citations,
      approve_single_language: true,
    });
    await refresh({ focus: "publication" });
    showStatus(draft.kind === "own" ? "Оригинал согласован. Выберите языки и способ публикации."
      : draft.kind === "external" ? "Решение редактора сохранено."
      : result.decision?.decision === "accepted"
        ? "Тексты согласованы. Выберите способ публикации."
        : "Исходный текст согласован. Ожидаются переводы.");
  };
  const apply = async (citations) => {
    requireSaved();
    citationMode.value = String(citations);
    citationMode.dispatchEvent(new Event("change"));
    if (!warning || !citations || draft.author_approved) return save(citations, null);
    node.hidden = false;
    reason.value = "";
    reason.focus();
  };
  bindForm(node, () => {
    const explanation = reason.value.trim();
    if (!explanation) throw new Error("Укажите причину решения.");
    return save(true, explanation);
  });
  const accept = button(draft.kind === "own" && original ? "Согласовать оригинал" : "Согласовано",
    () => apply(true), "primary");
  const without = button("Согласовано без фактчекинга", () => apply(false));
  accept.disabled = without.disabled = !ready;
  accept.hidden = approved && review.include_fact_citations;
  without.hidden = approved && !review.include_fact_citations;
  citationMode.addEventListener("change", () => { node.hidden = true; });
  const choices = [accept, without];
  if (!draft.has_release_approval) choices.push(button("Отказать и в архив", async () => {
    requireSaved();
    await api(`/content/${encodeURIComponent(draft.id)}/review`, "POST", {
      expected_version: review.version, expected_review_token: review.review_token,
      decision: "rejected", archive: true,
    });
    await onArchive();
    showStatus("Пост перемещён в архив.");
  }, "danger"));
  area.append(actions(...choices), node);
  return area;
}

const variantStates = {
  fits: "Полный текст помещается", invalid: "Площадка не принимает этот вариант", over_limit: "Текст превышает лимит",
  proposed: "Нужно согласовать сокращение", approved: "Сокращение согласовано",
};

function variantView(draft, item, photo, canDecide, refresh, requireSaved) {
  const node = element("div", undefined, { className: "stack" });
  const status = copy("");
  status.setAttribute("aria-live", "polite");
  const rendered = copy("");
  const units = { code_points: "символов", utf16_units: "ед. UTF-16", utf8_bytes: "байт", weighted: "единиц длины" };
  function show(result) {
    status.textContent = `${variantStates[result.state]}. ${result.used} из ${result.maximum} ${units[result.unit] ?? "единиц длины"}.`;
    if (result.reason) status.textContent += " " + result.reason;
    rendered.textContent = result.rendered;
  }
  show(item);
  node.append(status, rendered);
  if (photo) node.append(photo);
  if (!canDecide || !["over_limit", "proposed"].includes(item.state)) return node;
  const title = fieldInput("title", item.title || "", { required: Boolean(item.title), maxLength: 300 });
  const body = element("textarea", undefined, {
    name: "text", value: item.text, required: true, maxLength: 100000, className: "editorial-text",
  });
  const path = `/approvals/${encodeURIComponent(draft.id)}/variants/${encodeURIComponent(item.destination_id)}`;
  const values = () => ({ fingerprint: item.fingerprint, title: title.value || null, text: body.value });
  let visible = item.state === "proposed" ? JSON.stringify(values()) : null;
  const accept = button("Согласовать вариант", async () => {
    requireSaved();
    if (JSON.stringify(values()) !== visible) throw new Error("Сначала просмотрите изменённый вариант.");
    await api(path, "POST", values());
    await refresh();
    showStatus("Вариант для площадки согласован.");
  }, "primary");
  accept.disabled = !visible;
  let revision = 0;
  for (const input of [title, body]) input.addEventListener("input", () => {
    revision++;
    visible = null;
    accept.disabled = true;
    status.textContent = "Текст изменён. Обновите предпросмотр.";
  });
  const edit = form();
  if (item.title) edit.append(label("Заголовок для площадки", title));
  edit.append(label("Текст для площадки", body),
    actions(submitButton("Обновить предпросмотр"), accept));
  bindForm(edit, async () => {
    requireSaved();
    const current = revision;
    const payload = values();
    const inspected = await api(path, "POST", { ...payload, preview_only: true });
    if (current !== revision) return;
    show(inspected);
    visible = inspected.state === "proposed" ? JSON.stringify(payload) : null;
    accept.disabled = !visible;
  });
  node.append(edit);
  return node;
}

function previewPanel(draft, review, preview, canDecide, refresh, requireSaved) {
  const area = card("Предпросмотр выпуска");
  area.id = "post-preview";
  const own = draft.kind === "own";
  const photo = image(own && draft.image ? draft : preview || draft);
  const versions = review.languages;
  const selected = own && review.stage === "original"
    ? [draft.language] : draft.release_languages.length ? draft.release_languages : [draft.language];
  const options = Object.fromEntries(selected.map((lang) => [lang, languageName(lang)]));
  if (own && !selected.includes(draft.language)) {
    options[draft.language] = `${languageName(draft.language)} (оригинал вне выпуска)`;
  }
  const initial = selected.includes(draft.language) ? draft.language
    : own ? selected.find((lang) => versions[lang]?.text) || draft.language : selected[0];
  const view = select("preview_language", options, initial);
  const citationMode = select("fact_citations", {
    true: "Со ссылками фактчекинга", false: "Без ссылок фактчекинга",
  }, String(review.include_fact_citations));
  const showCitationMode = Object.values(versions).some((item) => item.text_with_fact_citations)
    || (canDecide && reviewVersions(draft, review).some(([, item]) => item.state === "warning"));
  const content = element("div", undefined, { className: "stack" });
  const destinations = select("preview_destination", { "": "Полный текст" }, "");
  const destinationLabel = label("Площадка предпросмотра", destinations);
  const citationLabel = label("Ссылки фактчекинга", citationMode);
  function setDestinations() {
    destinations.replaceChildren(new Option("Полный текст", ""));
    for (const item of preview?.destination_texts || []) {
      if (item.language === view.value) destinations.add(new Option(item.platform_name, item.destination_id));
    }
    destinationLabel.hidden = destinations.length < 2;
  }
  function render() {
    content.replaceChildren();
    const target = preview?.destination_texts?.find((item) => item.destination_id === destinations.value);
    citationLabel.hidden = !showCitationMode || Boolean(target);
    if (target) {
      content.append(variantView(draft, target, photo, canDecide && preview.variants_allowed, refresh, requireSaved));
      return;
    }
    const item = versions[view.value];
    if (photo && own) content.append(photo);
    if (item?.text) {
      if (item.title) content.append(element("strong", item.title));
      const text = citationMode.value === "true" ? item.text_with_fact_citations || item.text : item.text;
      content.append(copy(text));
      if (photo && !own) content.append(photo);
      const source = preview?.source?.url || draft.article_url || draft.source_url;
      if (source) content.append(externalLink(source));
      const tags = preview?.tags || draft.tags;
      if (tags.length) content.append(copy(tags.join(" ")));
    } else content.append(copy(draft.kind === "own" && !preview?.own_release && !preview?.approval?.current
      ? "Перевод для этого языка ещё не запрошен." : "Перевод для этого языка ещё не готов."));
  }
  view.addEventListener("change", () => { setDestinations(); render(); });
  destinations.addEventListener("change", render);
  citationMode.addEventListener("change", render);
  if (view.options.length > 1) area.append(label("Язык предпросмотра", view));
  area.append(destinationLabel, citationLabel, content);
  if (own && photo) {
    const error = element("div", undefined, { className: "stack", hidden: true });
    error.setAttribute("role", "alert");
    error.append(copy("Не удалось загрузить фото публикации."), actions(button("Загрузить фото ещё раз", () => {
      requireSaved();
      return refresh({ focus: "preview", keepReleaseInputs: true });
    })));
    photo.addEventListener("error", () => { error.hidden = false; });
    area.append(error);
  }
  setDestinations();
  render();
  return { area, photo, citationMode };
}

function updateAll(group) {
  const all = group.querySelector('input[name=""]');
  if (!all) return;
  const enabled = [...group.querySelectorAll('input:not([name=""])')].filter((box) => !box.disabled);
  all.disabled = !enabled.length;
  all.checked = enabled.length > 0 && enabled.every((box) => box.checked);
  all.indeterminate = !all.checked && enabled.some((box) => box.checked);
}

function checkboxGroup(caption, values, selected, name, allLabel) {
  const group = element("fieldset", undefined, { className: "roles" });
  group.append(element("legend", caption));
  if (values.length > 1) {
    const all = fieldInput("", "", { type: "checkbox" });
    all.addEventListener("change", () => {
      for (const box of group.querySelectorAll('input:not([name=""])')) {
        if (!box.disabled) box.checked = all.checked;
      }
    });
    group.append(label(allLabel, all));
  }
  for (const [value, title] of values) {
    group.append(label(title, fieldInput(name, value, {
      type: "checkbox", checked: selected.includes(value),
    })));
  }
  group.addEventListener("change", () => updateAll(group));
  updateAll(group);
  return group;
}

function platformChannels(channels, allowed, routes = {}) {
  const result = new Map();
  for (const platform of channels) {
    if (!platform.enabled) continue;
    // Явный выбор маршрутов в API ограничивает только соответствующую площадку.
    const pinned = platform.destinations.some((item) => Object.hasOwn(routes, item.id));
    const destinations = platform.destinations.filter((item) =>
      item.enabled && item.url && allowed.includes(item.language)
      && (!pinned || Object.hasOwn(routes, item.id)));
    if (destinations.length) result.set(platform.name, destinations);
  }
  return result;
}

function enabledLanguages(byPlatform, names, allowed) {
  if (!names.length) return allowed;
  const enabled = new Set(names.flatMap((name) =>
    (byPlatform.get(name) || []).map((item) => item.language)));
  return allowed.filter((language) => enabled.has(language));
}

function accountSetupNotes(preview, channels) {
  const notes = [];
  let needsAccess = false;
  let needsControlPost = false;
  for (const target of preview.targets) {
    const channel = channels.find((item) => item.id === target.platform_id);
    const account = channel?.destinations.find((item) => item.id === target.destination_id);
    if (!account) continue;
    const scope = channel.credential_mode === "shared" ? "shared" : account.id;
    const configured = account.credentials_configured || (scope === "shared" && channel.shared_credentials_configured);
    const variant = preview.destination_texts.find((item) => item.destination_id === account.id);
    const name = `${channel.name} · ${languageName(account.language)}`;
    if (account.control_route_id && !account.qualified_at) {
      needsControlPost = true;
      const line = copy(`${name}. Доступ подключён. Для «Опубликовать сейчас» сначала подтвердите контрольную публикацию. `);
      line.append(element("a", "Открыть контрольную публикацию", {
        href: `/manage/settings/platforms#platform-${channel.id}/control-${account.control_route_id}`,
      }));
      notes.push(line);
      continue;
    }
    if (variant && ["invalid", "over_limit", "proposed"].includes(variant.state)) {
      notes.push(copy(`${name}. Проверьте вариант текста для площадки в предпросмотре.`));
      continue;
    }
    const reason = !channel.adapter ? "Подключите адаптер площадки."
      : configured ? "Проверьте готовность аккаунта в настройках площадки." : "Подключите аккаунт для отправки.";
    const line = copy(`${name}. ${reason} `);
    const connect = channel.adapter && !configured;
    if (connect) needsAccess = true;
    const link = element("a", connect ? `Подключить ${channel.name}` : `Настройки ${channel.name}`, {
      href: `/manage/settings/platforms#platform-${channel.id}${connect ? "/access-" + scope : ""}`,
    });
    line.append(link);
    notes.push(line);
  }
  return { notes, needsAccess, needsControlPost };
}

function publicationPanel(draft, review, preview, { photo, citationMode }, refresh, afterApproval, timeZone,
    canChange, requireSaved, sourceDetails, profile, channels) {
  const area = card("Публикация");
  area.id = "post-publication";
  if (!channels) {
    area.append(copy("Не удалось загрузить площадки. Обновите карточку перед выпуском."),
      actions(button("Обновить карточку", () => { requireSaved(); return refresh({ keepReleaseInputs: true }); })));
    return area;
  }
  const own = draft.kind === "own";
  const autoSave = own && canChange && review.stage === "localized"
    && !preview.own_release && !preview.approval?.current;
  let languageForm;
  let readDestinations = () => ({
    platform_names: preview.selected_platform_names, automatic_routes: preview.selected_automatic_routes,
  });
  const chosenLanguages = () => languageForm
    ? Array.from(languageForm.querySelectorAll('input[name="language"]:checked'), (box) => box.value)
    : draft.release_languages;
  const selections = new Map();
  function addSelectionForm(node) {
    selections.set(node, new URLSearchParams(new FormData(node)).toString());
    area.append(node);
  }
  const selectionChanged = () => Array.from(selections).some(([node, initial]) =>
    new URLSearchParams(new FormData(node)).toString() !== initial);
  const path = `/approvals/${encodeURIComponent(draft.id)}`;
  const draftPath = `/content/${encodeURIComponent(draft.id)}`;
  const allowed = draft.available_release_languages || draft.release_languages;
  const selected = preview.selected_platform_names;
  const byPlatform = platformChannels(channels, allowed, preview.selected_automatic_routes);
  const platforms = [...new Set([...byPlatform.keys(), ...selected])];
  const jointSelection = draft.kind !== "development" && platforms.length > 0;
  if (canChange && allowed.length > 1) {
    const node = form();
    const languages = checkboxGroup("Языки публикации", allowed.map((lang) => [lang, languageName(lang)]),
      draft.release_languages, "language", "Все языки");
    languages.disabled = own && review.stage === "original";
    languageForm = node;
    node.append(languages);
    if (!autoSave && !jointSelection) {
      const save = submitButton("Сохранить языки");
      save.disabled = languages.disabled;
      node.append(actions(save));
      bindForm(node, async () => {
        requireSaved();
        const chosen = chosenLanguages();
        if (!chosen.length) throw new Error("Выберите хотя бы один язык публикации.");
        await api(`${draftPath}/release-languages`, "PUT", { version: draft.version, languages: chosen });
        await refresh();
      });
    }
    addSelectionForm(node);
  } else if (allowed.length === 1) {
    area.append(copy(`Язык публикации · ${languageName(allowed[0])}`));
  } else if (draft.release_languages.length) {
    const names = draft.release_languages.map((language) => languageName(language));
    area.append(copy(`Языки публикации · ${names.join(", ")}`));
  } else if (draft.material_language) {
    area.append(copy("Для языка исходной статьи нет подходящего языка публикации."));
  } else if (canChange && !preview.approval) {
    const tags = new Set([...profile.languages.map((item) => item.split("-")[0]), "en"]);
    area.append(choiceForm("Язык оригинала", [
      label("Язык исходной статьи", select("language", {
        "": "Выберите язык", ...Object.fromEntries(Array.from(tags, (tag) => [tag, languageName(tag)])),
      }, sourceDetails?.material_language || "", { required: true })),
    ], "Подтвердить язык", async (node) => {
      requireSaved();
      await api(`${draftPath}/material`, "PUT", {
        version: draft.version, material_language: field(node, "language"),
        article_url: draft.article_url || sourceDetails?.article_url || null,
      });
      await refresh();
    }));
  }
  if (draft.kind === "development") {
    const scope = element("fieldset", undefined, { className: "roles" });
    scope.append(element("legend", "Каналы для этой новости"));
    const channels = preview.development_channels || [];
    if (!channels.length) scope.append(copy("Пока нет каналов на языках выпуска."));
    for (const channel of channels) {
      const checkbox = fieldInput("developmentChannel", channel.destination_id, {
        type: "checkbox", checked: channel.included, disabled: !canChange,
      });
      checkbox.addEventListener("change", async () => {
        scope.disabled = true;
        try {
          requireSaved();
          await api(`${path}/channels/${channel.destination_id}`, "PUT", { included: checkbox.checked });
          await refresh();
        } catch (error) {
          checkbox.checked = channel.included;
          showStatus(error.message, true);
        } finally {
          scope.disabled = false;
        }
      });
      scope.append(label(`${channel.platform_name} · ${languageName(channel.language)}`, checkbox));
    }
    area.append(scope);
  } else if (canChange && platforms.length) {
    const node = form();
    const group = checkboxGroup("Площадки", platforms.map((name) => [name, name]),
      selected, "platform", "Все площадки");
    node.append(group);
    const names = () => new FormData(node).getAll("platform");
    if (languageForm) {
      const languages = languageForm.querySelector("fieldset");
      const boxes = [...languages.querySelectorAll('input[name="language"]')];
      function syncLanguages() {
        const checked = names();
        const enabled = enabledLanguages(byPlatform, checked, allowed);
        const allSelected = checked.length > 0 && languages.querySelector('input[name=""]').checked;
        for (const box of boxes) {
          box.disabled = !enabled.includes(box.value);
          box.checked = !box.disabled && (box.checked || allSelected);
        }
        updateAll(languages);
      }
      group.addEventListener("change", syncLanguages);
      syncLanguages();
    }
    readDestinations = (languages) => {
      const chosen = names().filter((name) => byPlatform.get(name)?.some(
        (item) => languages.includes(item.language)));
      const retained = channels.filter((channel) => chosen.includes(channel.name))
        .flatMap((channel) => channel.destinations)
        .filter((item) => Object.hasOwn(preview.selected_automatic_routes, item.id));
      return {
        platform_names: chosen,
        automatic_routes: Object.fromEntries(retained.map((item) =>
          [item.id, preview.selected_automatic_routes[item.id]])),
      };
    };
    if (!autoSave) {
      const toReview = own && review.stage === "original";
      node.append(actions(submitButton(toReview ? "Сохранить и перейти к согласованию" : "Сохранить выбор")));
      bindForm(node, async () => {
        requireSaved();
        const languages = chosenLanguages();
        if (!languages.length) throw new Error("Выберите хотя бы один язык публикации.");
        await api(`${path}/destinations`, "PUT", {
          expected_version: preview.selection_version, ...readDestinations(languages),
          release_languages: { version: draft.version, languages },
        });
        await refresh({ focus: toReview ? "preview" : null });
      });
    }
    addSelectionForm(node);
  }
  const waitingForChannel = own && preview.own_release_ready && !preview.own_immediate_available
    && ["automatic_route_unavailable", "choose_destinations", "unavailable_platforms", "review_pending"].includes(preview.blocker);
  if (preview.blocker && !waitingForChannel && !["material_language_required", "review_pending"].includes(preview.blocker)) {
    area.append(copy(draft.kind === "development" && preview.blocker === "choose_destinations"
      ? "Все каналы этой новости исключены из медиаплана."
      : blockers[preview.blocker] || "Проверьте условия выпуска."));
  }
  if (preview.external_plan) {
    const plan = preview.external_plan;
    if (plan.ranking) {
      area.append(copy(`Оценка ${plan.score}/30 · трендовость ${plan.ranking.trend}, важность ${plan.ranking.importance}, интерес ${plan.ranking.interest}.`));
      area.append(copy(plan.ranking.reason));
      if (!plan.ranking.trend_supported) area.append(copy("Мало данных о тренде."));
    }
    const active = plan.slot_until && new Date(plan.slot_until) > new Date();
    if (plan.started) {
      area.append(copy("Отправка началась. Результаты доступны в медиаплане."));
    } else if (active) {
      const slot = new Intl.DateTimeFormat("ru", {
        dateStyle: "short", timeStyle: "short", timeZone,
      }).format(new Date(plan.slot_at));
      area.append(copy(plan.urgent ? "Место для срочного выпуска выделено." : `Выпуск · ${slot}`));
    } else {
      area.append(copy(plan.score === null ? "Пост ждёт оценки." : "Пост ждёт отбора на выпуск."));
    }
    if (canChange && !plan.started && preview.targets.length && !(active && plan.urgent)) {
      const urgent = button("Опубликовать сейчас", async () => {
        requireSaved();
        await api(`${path}/urgent`, "POST", { expected_preview_token: preview.preview_token });
        await refresh();
        showStatus("Место для срочного выпуска выделено.");
      }, "primary");
      const syncUrgent = () => { urgent.disabled = selectionChanged(); };
      for (const node of selections.keys()) node.addEventListener("change", syncUrgent);
      syncUrgent();
      area.append(actions(urgent));
    }
    return area;
  }
  const ready = (own ? preview.own_release_ready : preview.texts_ready) && review.version === preview.draft_version;
  const queueAllowed = !preview.blocker || (own && preview.blocker === "review_pending")
    || ["choose_destinations", "unavailable_platforms", "automatic_route_unavailable"].includes(preview.blocker);
  if (preview.own_release) {
    const request = preview.own_release;
    if (request.publish_now) area.append(copy("Запрошена публикация сейчас. Пост выйдет после подготовки выбранных версий."));
    else if (request.scheduled_at) {
      const slot = new Intl.DateTimeFormat("ru", { dateStyle: "short", timeStyle: "short", timeZone }).format(new Date(request.scheduled_at));
      area.append(copy(`Пост в очереди на ${slot} (${timeZone}).`));
    } else area.append(copy("Пост в очереди."));
    const pending = Object.entries(review.languages)
      .filter(([language, item]) => language !== draft.language && ["missing", "stale"].includes(item.state))
      .map(([language]) => languageName(language));
    if (pending.length) area.append(copy(`Ожидаем перевод (${pending.join(", ")}).`));
    area.append(actions(button("Обновить состояние", () => { requireSaved(); return refresh(); })));
    return area;
  }
  if (canChange && !preview.approval?.current) {
    const time = ready && own ? fieldInput("time", "", { type: "datetime-local" }) : null;
    if (time) area.append(label(`Дата и время выпуска · ${timeZone} (необязательно)`, time));
    let publishing = false;
    let publishError = "";
    let receipt = "";
    let saveTimer;
    let confirmLanguages = autoSave && selectionChanged();
    let saveError = "";
    let reloadNeeded = false;
    async function saveSelection() {
      if (!area.isConnected || !selectionChanged() || !chosenLanguages().length) return;
      confirmLanguages = false;
      const workspace = area.parentElement;
      const focused = area.contains(document.activeElement) ? document.activeElement : null;
      try {
        requireSaved();
        const languages = chosenLanguages();
        workspace.inert = true;
        await api(`${path}/destinations`, "PUT", {
          expected_version: preview.selection_version, ...readDestinations(languages),
          own_languages: { version: draft.version, languages },
        });
        await refresh({ keepReleaseInputs: true });
        if (focused?.name && workspace.isConnected) {
          workspace.inert = false;
          Array.from(workspace.querySelectorAll('input[type="checkbox"]'))
            .find((input) => input.name === focused.name && input.value === focused.value)
            ?.focus({ preventScroll: true });
        }
      } catch (error) {
        reloadNeeded = error.status === 409;
        saveError = error.message || "Не удалось сохранить выбор.";
        update();
      } finally {
        workspace.inert = false;
      }
    }
    const retry = button("Повторить сохранение", () => {
      if (!reloadNeeded) return saveSelection();
      requireSaved();
      return refresh({ keepReleaseInputs: true });
    });
    const publish = async (now) => {
      if (publishing || receipt) return;
      publishing = true;
      publishError = "";
      area.inert = true;
      update();
      try {
        requireSaved();
        if (!draft.author_approved && citationMode.value !== String(preview.include_fact_citations)) {
          throw new Error("Согласуйте выбранный вариант в предпросмотре.");
        }
        await api(path, "POST", {
          expected_preview_token: preview.preview_token,
          publish_now: now,
          scheduled_at: now ? null : editorialInstant(time?.value, timeZone),
          ...(draft.author_approved ? { include_fact_citations: citationMode.value === "true" } : {}),
        });
        receipt = now ? "Отправка запрошена. Результат появится в медиаплане."
          : waitingForChannel && accountSetup.needsAccess ? "Пост в очереди. Отправка ждёт подключения выбранного канала."
          : waitingForChannel && accountSetup.needsControlPost ? "Пост в очереди. Отправка ждёт контрольной публикации."
          : "Пост в очереди.";
        releaseButtons.remove();
        await afterApproval(receipt);
        showStatus(receipt);
      } catch (error) {
        publishError = receipt ? receipt + " Обновите список постов."
          : error.message || "Не удалось отправить запрос на выпуск.";
      } finally {
        publishing = false;
        area.inert = false;
        update();
      }
    };
    const immediate = button("Опубликовать сейчас", () => publish(true), "primary");
    const queue = button("Опубликовать в очередь", () => publish(false));
    const releaseButtons = actions(immediate, queue);
    const setup = element("div");
    const accountSetup = accountSetupNotes(preview, channels);
    setup.append(...accountSetup.notes);
    const state = copy("");
    state.setAttribute("role", "status");
    const update = () => {
      const changed = !draft.author_approved && citationMode.value !== String(preview.include_fact_citations);
      const unsavedSelection = selectionChanged();
      const photoMissing = preview.image && (!photo?.complete || !photo.naturalWidth);
      queue.disabled = !ready || publishing || !queueAllowed || Boolean(changed || photoMissing || unsavedSelection);
      immediate.disabled = queue.disabled || (own ? !preview.own_immediate_available : Boolean(preview.blocker));
      const missingRoute = own && ready && !preview.own_immediate_available;
      retry.hidden = !autoSave || !(saveError || (confirmLanguages && chosenLanguages().length));
      retry.textContent = confirmLanguages ? "Сохранить выбор"
        : reloadNeeded ? "Обновить карточку" : "Повторить сохранение";
      setup.hidden = !missingRoute || unsavedSelection;
      queue.classList.toggle("primary", own && !queue.disabled && immediate.disabled);
      immediate.classList.toggle("primary", !own || !immediate.disabled);
      state.hidden = !publishError && ready && !(changed || photoMissing || unsavedSelection || missingRoute);
      if (publishError) state.textContent = publishError;
      else if (autoSave && unsavedSelection) state.textContent = !chosenLanguages().length
        ? "Выберите хотя бы один язык публикации."
        : confirmLanguages ? "Состав каналов изменился. Проверьте языки и сохраните выбор."
          : saveError || "Сохраняем выбор…";
      else if (unsavedSelection) state.textContent = "Сохраните выбор площадок и языков перед выпуском.";
      else if (!ready) {
        state.textContent = review.stage === "original" && draft.kind === "own"
          ? "Согласуйте исходный текст, затем выберите языки выпуска."
          : own ? "Дождитесь подготовки текстов и завершения начатой проверки фактов."
            : "Согласуйте тексты перед публикацией.";
      } else if (changed) state.textContent = "Согласуйте выбранный вариант в предпросмотре.";
      else if (photoMissing) state.textContent = !photo || photo.complete
        ? "Фото выпуска недоступно. Откройте предпросмотр снова."
        : "Загружаем фото выпуска.";
      else if (missingRoute && !queueAllowed) state.hidden = true;
      else if (missingRoute) state.textContent = setup.childElementCount
        ? "Этот пост уже можно поставить в очередь."
        : "Можно поставить пост в очередь. Для отправки выберите площадку с готовым каналом на выбранном языке.";
    };
    for (const node of selections.keys()) node.addEventListener("change", () => {
      confirmLanguages = false;
      saveError = "";
      publishError = "";
      reloadNeeded = false;
      update();
      if (autoSave) {
        clearTimeout(saveTimer);
        saveTimer = setTimeout(saveSelection, 180);
      }
    });
    citationMode.addEventListener("change", update);
    photo?.addEventListener("load", update);
    photo?.addEventListener("error", update);
    update();
    area.append(setup, state, releaseButtons, retry);
  }
  return area;
}

function showReviewPresence(badge, presence, acquired = presence?.mine) {
  const message = presence && (acquired ? "Вы взяли в работу"
    : presence.mine ? "У вас уже открыт обзор" : `В работе у ${presence.editor}`);
  badge.hidden = !message;
  if (badge.textContent !== (message || "")) badge.textContent = message || "";
  badge.closest(".card").classList.toggle("editorial-in-review", Boolean(presence));
}

export async function mountEditorial(initialPost) {
  const profile = await api("/content/languages");
  const area = records();
  let generation = 0;
  let source = "internal";
  const pages = new Map();
  const searches = { internal: "", external: "" };
  const intakeState = { open: false, view: "editorial" };
  let reviewSession;
  let timer;
  const sourceLookups = new Map();
  const photoLookups = new Set();
  let feedFilters = { platform_id: "", from_date: "", to_date: "", search: "" };

  function endReview() {
    const previous = reviewSession;
    reviewSession = undefined;
    sourceLookups.clear();
    photoLookups.clear();
    if (!previous) return;
    const release = () => api(`${previous.path}?workspace_id=${previous.workspaceId}`,
      "DELETE", undefined, {}, { keepalive: true }).catch(() => {});
    if (previous.pending) {
      return previous.pending.then((result) => {
        if (previous.acquired || result.acquired) return release();
      }, () => previous.acquired ? release() : undefined);
    }
    if (previous.acquired) return release();
  }
  window.addEventListener("pagehide", () => {
    generation += 1;
    clearInterval(timer);
    void endReview();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) location.reload();
  });

  async function presenceFor(ids) {
    const search = new URLSearchParams(ids.map((id) => ["draft_id", id]));
    const rows = await api(`/content/review-sessions?${search}`);
    return new Map(rows.map((row) => [row.draft_id, row]));
  }

  async function claim(workspace) {
    workspace.pending ??= api(workspace.path, "PUT", { workspace_id: workspace.workspaceId });
    try {
      const result = await workspace.pending;
      workspace.acquired = result.acquired;
      return result;
    } finally {
      workspace.pending = undefined;
    }
  }

  async function open(id, tryClaim = true, onClose, focus = "preview") {
    const current = ++generation;
    clearInterval(timer);
    if (reviewSession?.id !== id) await endReview();
    if (current !== generation) return;
    try {
      await renderDraft(id, current, tryClaim, onClose, focus);
    } catch (error) {
      if (current === generation) await endReview();
      throw error;
    }
  }

  async function renderDraft(id, current, tryClaim, onClose, focus) {
    const encoded = encodeURIComponent(id);
    const draftPath = `/content/${encoded}`;
    const previewPath = `/approvals/${encoded}`;
    let draft = await api(draftPath);
    if (current !== generation) return;
    const canApprove = can("approve_publication");
    const canReview = !draft.archived_at && (draft.can_edit || canApprove);
    if (canReview) {
      reviewSession ??= { id, workspaceId: crypto.randomUUID(), path: `/content/${encoded}/review-session` };
    }
    const workspace = reviewSession;
    const status = canReview && tryClaim ? await claim(workspace)
      : { presence: (await presenceFor([id])).get(id), acquired: false };
    if (current !== generation) return;
    const editable = draft.can_edit && status.acquired;
    const canDecide = canApprove && status.acquired;
    const telegram = /^https:\/\/(?:t\.me|telegram\.me)\//i.test(draft.source_url || "");
    const needSource = draft.kind === "external" && (
      !draft.material_language || (telegram && !draft.article_url)
    );
    if (needSource && !sourceLookups.has(id)) {
      sourceLookups.set(id, api(`${draftPath}/source-details`).catch(() => null));
    }
    let [preview, sourceDetails] = await Promise.all([
      canApprove && !draft.archived_at ? api(previewPath) : null, needSource ? sourceLookups.get(id) : null,
    ]);
    if (current !== generation) return;
    if (editable && draft.kind === "external" && !draft.has_release_approval) {
      const article = draft.article_url || sourceDetails?.article_url;
      const language = sourceDetails ? sourceDetails.material_language : draft.material_language;
      let changed = false;
      if (can("manage_sources") && ((article && article !== draft.article_url)
          || (language && language !== draft.material_language))) {
        const narrowed = draft.release_languages.length < draft.available_release_languages.length;
        const kept = narrowed && language === draft.material_language ? draft.release_languages : null;
        const updated = await api(`${draftPath}/material`, "PUT", {
          version: draft.version, article_url: article || null, material_language: language || null,
          release_languages: kept,
        }).catch(() => null);
        if (updated) { draft = updated; changed = true; }
      }
      if (current !== generation) return;
      if (telegram && !draft.image && !photoLookups.has(id)) {
        photoLookups.add(id);
        const attached = await api(`${draftPath}/image/original?version=${draft.version}`, "POST")
          .catch(() => null);
        if (attached) { draft = { ...draft, ...attached }; changed = true; }
      }
      if (current !== generation) return;
      if (changed && canApprove) preview = await api(previewPath);
    }
    const [review, tagItems, quota, channels] = await Promise.all([
      api(`${draftPath}/review`),
      editable ? api("/tags") : [],
      canApprove ? api("/distribution/external-quota") : null,
      canDecide && draft.kind !== "development" ? api("/channels").catch(() => null) : [],
    ]);
    if (current !== generation) return;
    if (draft.kind !== "own") {
      const group = draft.kind === "external" ? "external" : "internal";
      source = group;
    }
    const refresh = async ({ keepReleaseInputs = false, focus = null } = {}) => {
      if (current !== generation) return;
      const inputs = keepReleaseInputs ? Array.from(area.querySelectorAll(
        "select[name=preview_language], select[name=preview_destination], select[name=fact_citations], input[name=time], input[name=tag]",
      ), (input) => ({ name: input.name, value: input.value, checked: input.checked })) : [];
      await open(id, true, onClose, focus);
      if (generation !== current + 1) return;
      for (const saved of inputs) {
        const fields = area.querySelectorAll(`[name="${saved.name}"]`);
        if (saved.name === "tag") {
          const tag = Array.from(fields).find((item) => item.value === saved.value);
          if (tag) tag.checked = saved.checked;
        } else if (fields[0] && (saved.name === "time" ||
            Array.from(fields[0].options).some((item) => item.value === saved.value))) {
          fields[0].value = saved.value;
          fields[0].dispatchEvent(new Event("change"));
        }
      }
      if (keepReleaseInputs) {
        area.querySelector('input[name="tag"]')?.form.dispatchEvent(new Event("change"));
      }
    };
    const info = element("section", undefined, { className: "card stack" });
    const badge = element("p", undefined, { className: "editorial-review-badge" });
    badge.setAttribute("aria-live", "polite");
    info.append(draft.archived_at ? copy("В архиве") : badge);
    if (!draft.archived_at) {
      showReviewPresence(badge, status.presence, status.acquired);
    }
    if (draft.editor_requested_at && !draft.has_release_approval) info.append(copy("Передано редактору"));
    addOrigin(info, "Оригинал", draft.source_url);
    addOrigin(info, "Статья", draft.article_url || sourceDetails?.article_url);
    let take;
    if (canReview && !status.acquired) {
      take = button("Взять в работу", () => open(id, true, onClose));
      take.disabled = Boolean(status.presence);
      info.append(actions(take));
    }
    const editor = draftEditor(draft, review, editable, refresh);
    const requireSaved = () => {
      if (editor.dirty()) throw new Error("Сохраните изменения заголовка и текста.");
    };
    const own = draft.kind === "own";
    if (own) {
      info.id = "post-editor";
      info.append(element("h2", "Текст поста"));
    }
    info.append(editor.node);
    if (tagItems.length) info.append(tagForm(tagItems, draft.tags, async (tags) => {
      requireSaved();
      await api(`/content/${encoded}/tags`, "PUT", { version: draft.version, tags });
      await refresh();
    }));
    const visibleVersions = reviewVersions(draft, review);
    const factReport = factReportPanel(visibleVersions);
    if (canDecide && (draft.author_approved || draft.kind === "development")) {
      factReport.append(actions(button("Проверить факты", async () => {
        requireSaved();
        const result = await api(`${draftPath}/fact-check`, "POST");
        await refresh();
        showStatus(result.status === "queued" ? "Проверка фактов в очереди." : "Проверка фактов завершена.");
      })));
    }
    const shownPreview = previewPanel(draft, review, preview, canDecide, refresh, requireSaved);
    if (own && editable) shownPreview.area.append(...ownPhotoControls(draft, refresh, requireSaved));
    shownPreview.area.append(reviewControls(draft, review, refresh, visibleVersions,
      canDecide, requireSaved, shownPreview.citationMode, preview?.approval?.current, expired, preview?.external_plan));
    const backToPosts = onClose || (draft.archived_at ? expired : own ? compose : list);
    const panels = own ? [tabs("own"), shownPreview.area, info, factReport] : [info, factReport, shownPreview.area];
    if (preview) {
      const afterApproval = own ? compose : () => list();
      panels.push(publicationPanel(draft, review, preview, shownPreview, refresh, afterApproval,
        quota.timezone, canDecide, requireSaved, sourceDetails, profile, channels));
    }
    if (editable && can("process_inbox") && !own && !draft.editor_requested_at && !draft.has_release_approval) {
      panels.push(actions(button("Передать редактору", async () => {
        requireSaved();
        await api(`${draftPath}/editor-review-request?version=${draft.version}`, "PUT");
        await backToPosts();
        showStatus("Черновик передан редактору.");
      })));
    }
    panels.push(actions(button("Назад к списку", () => {
      if (!editor.dirty() || window.confirm("Отменить несохранённые правки и вернуться к списку?")) {
        return backToPosts();
      }
    })));
    panels.push(editHistory(draftPath, pages, () => current === generation));
    area.replaceChildren(...panels);
    if (own && focus) focusPostSection(focus);
    if (draft.archived_at) return;
    let updating = false;
    timer = setInterval(async () => {
      if (updating || current !== generation || (!status.acquired && document.hidden)) return;
      updating = true;
      try {
        if (status.acquired) {
          const renewed = await claim(workspace);
          if (current === generation && !renewed.acquired) {
            await open(id, false, onClose);
            showStatus("Обзор завершён. Черновик открыл другой редактор.");
          }
        } else {
          const presence = (await presenceFor([id])).get(id);
          if (current !== generation) return;
          showReviewPresence(badge, presence, false);
          if (take) take.disabled = Boolean(presence);
        }
      } catch {
        // Repeat on the next interval. The server checks access before saving.
      } finally {
        updating = false;
      }
    }, status.acquired ? 30_000 : 5_000);
  }

  async function compose(message = "") {
    const current = ++generation;
    clearInterval(timer);
    await endReview();
    if (current !== generation) return;
    const canPublish = can("approve_publication");
    const channels = canPublish ? await api("/channels").catch(() => null) : [];
    if (current !== generation) return;
    const photo = photoPicker("Изображение (PNG или JPEG, до 5 МиБ)");
    const extra = [...photo.controls];
    const byPlatform = platformChannels(channels || [], profile.languages);
    if (canPublish) {
      if (byPlatform.size) {
        extra.push(checkboxGroup("Площадки публикации", Array.from(byPlatform.keys(), (name) => [name, name]),
          [], "platform", "Все площадки"));
      } else {
        extra.push(copy(channels ? "Нет включённых площадок с аккаунтом на рабочих языках редакции."
          : "Не удалось загрузить площадки. Вы сможете выбрать их в сохранённом черновике."));
      }
    }
    const editor = textForm(null, "Сохранить черновик", profile, async (data, node, key, submitter) => {
      const file = photo.input.files[0];
      const platformNames = new FormData(node).getAll("platform");
      const prepareRelease = submitter?.value === "prepare";
      if (file && file.size > 5 * 1024 * 1024) {
        throw new Error("Максимальный размер изображения — 5 МиБ.");
      }
      const draft = await api("/content", "POST", { ...data, author_approved: true }, { "Idempotency-Key": key });
      const path = `/content/${encodeURIComponent(draft.id)}`;
      const problems = [];
      if (platformNames.length) {
        try {
          const languages = enabledLanguages(byPlatform, platformNames, draft.release_languages);
          const saved = await api(`/approvals/${encodeURIComponent(draft.id)}/destinations`, "PUT", {
            expected_version: 0, platform_names: platformNames,
            own_languages: { version: draft.version, languages },
          });
          draft.version = saved.draft_version;
        } catch (error) {
          problems.push(`Проверьте выбор площадок. ${error.message}`);
        }
      }
      if (file) {
        const upload = new FormData();
        upload.append("image", file);
        try {
          await api(`${path}/image?version=${draft.version}`, "PUT", upload);
        } catch (error) {
          problems.push(`Проверьте загрузку изображения. ${error.message}`);
        }
      }
      if (current !== generation) return;
      await open(draft.id, true, compose, prepareRelease || problems.length ? "preview" : "editor");
      if (problems.length) showStatus(`Черновик сохранён. ${problems.join(" ")}`, true);
      else showStatus(prepareRelease ? "Проверьте предпросмотр и согласуйте оригинал." : "Черновик сохранён.");
    }, {}, extra);
    if (canPublish) {
      const prepare = submitButton("К согласованию и публикации");
      prepare.value = "prepare";
      const controls = editor.querySelector(".editorial-actions");
      controls.querySelector("button").classList.remove("primary");
      controls.prepend(prepare);
    }
    const draftList = card("Черновики своих постов");
    const notice = copy(message);
    notice.setAttribute("role", "status");
    notice.tabIndex = -1;
    notice.hidden = !message;
    const ownPosts = pageList({
      title: "Черновики своих постов", key: "own", path: "/content", pages,
      active: () => current === generation, params: { source_group: "own", release_approved: false },
      empty: "Черновиков пока нет.",
      render: (drafts) => drafts.map((draft) => {
        const row = actions(element("strong", draft.title || "Черновик без заголовка"),
          button("Открыть черновик", () => open(draft.id, true, compose)));
        if (can("create_content")) row.append(button("Удалить", async () => {
          const title = draft.title ? `«${draft.title}»` : "без заголовка";
          if (!window.confirm(`Удалить черновик ${title}?`)) return;
          try {
            await api(`/content/${encodeURIComponent(draft.id)}?version=${draft.version}`, "DELETE");
            notice.textContent = "Черновик удалён.";
            await ownPosts.load();
          } catch (error) {
            notice.textContent = error.message || "Не удалось удалить черновик.";
          }
          notice.hidden = false;
          notice.focus();
        }, "danger"));
        return row;
      }),
    });
    await ownPosts.load();
    if (current !== generation) return;
    draftList.append(notice, ownPosts.root);
    area.replaceChildren(tabs("own"), editor, draftList);
    if (message) notice.focus();
  }

  function tabs(active) {
    const nav = element("nav", undefined, { className: "editorial-tabs" });
    nav.setAttribute("aria-label", "Разделы постов");
    const entries = [
      ...Object.entries(sourceGroups).map(([group, title]) => [group, title, () => list({ group })]),
      ["feed", "Лента", () => feed()],
      ["expired", "Скисшие посты", () => expired()],
    ];
    if (can("create_content")) entries.push(["own", "Написать свой пост", compose]);
    for (const [key, title, go] of entries) {
      const tab = button(title, go);
      tab.setAttribute("aria-pressed", String(key === active));
      nav.append(tab);
    }
    return nav;
  }

  async function feed(filters = feedFilters) {
    const current = ++generation;
    clearInterval(timer);
    await endReview();
    if (current !== generation) return;
    const filtersForm = form({ className: "editorial-feed-filters" });
    const feedPosts = pageList({
      title: "Лента", key: "feed", pages, path: "/content/feed", active: () => current === generation,
      params: Object.fromEntries(Object.entries(filters).filter(([, value]) => value)),
      empty: "Публикаций по этим условиям нет.",
      render(result) {
        if (!filtersForm.childElementCount) {
          const choices = { "": "Все площадки", ...Object.fromEntries(result.platforms.map((item) => [item.id, item.name])) };
          filtersForm.append(
            label("Площадка", select("platform_id", choices, filters.platform_id)),
            label("Дата с", fieldInput("from_date", filters.from_date, { type: "date" })),
            label("Дата по", fieldInput("to_date", filters.to_date, { type: "date" })),
            label("Поиск по постам", fieldInput("search", filters.search, { maxLength: 120 })),
            submitButton("Найти"),
          );
          bindForm(filtersForm, (node) => feed(Object.fromEntries(new FormData(node))));
        }
        return result.posts.map((item) => {
          const row = card(item.title || "Пост без заголовка");
          row.append(copy([item.platform_name, languageName(item.language),
            timeText(item.published_at, result.timezone)].join(" · ")));
          const body = element("details");
          body.append(element("summary", "Читать пост"), copy(item.text));
          row.append(body);
          if (item.publication_url) row.append(externalLink(item.publication_url));
          return row;
        });
      },
    });
    await feedPosts.load();
    if (current !== generation) return;
    feedFilters = filters;
    area.replaceChildren(tabs("feed"), filtersForm, feedPosts.root);
  }

  async function expired() {
    const current = ++generation;
    clearInterval(timer);
    await endReview();
    const active = () => current === generation;
    if (!active()) return;
    const leftTitle = "Скисшие";
    const rightTitle = "Архив несогласованных материалов";
    const outdated = pageList({
      title: leftTitle, key: "expired", pages, path: "/content/expired", active,
      empty: "Скисших постов нет.",
      render: (items) => items.map((item) => {
        const row = card(item.title || "Пост без заголовка");
        if (item.source_name) row.append(copy(item.source_name));
        if (item.source_url) row.append(externalLink(item.source_url));
        row.append(copy(`Срок истёк ${timeText(item.expires_at)}`));
        if (can("approve_publication")) row.append(actions(button("Вернуть в очередь", async () => {
          await api(`/content/${encodeURIComponent(item.id)}/requeue`, "POST", { approval_id: item.approval_id });
          if (!active()) return;
          await outdated.load();
          showStatus("Пост возвращён в очередь.");
        })));
        return row;
      }),
    });
    const archive = pageList({
      title: rightTitle, key: "archive", pages, path: "/content", params: { archived: true }, active,
      empty: "Архив пуст.",
      render: (items) => items.map((item) => {
        const row = card(item.title || "Пост без заголовка");
        row.append(copy(timeText(item.archived_at)), actions(
          button("Открыть пост", () => open(item.id, false, expired)),
        ));
        return row;
      }),
    });
    await Promise.all([outdated.load(), archive.load()]);
    if (!active()) return;
    const board = element("div", undefined, { className: "editorial-board" });
    board.append(postColumn(leftTitle, "expired-posts", outdated.root),
      postColumn(rightTitle, "archived-posts", archive.root));
    area.replaceChildren(tabs("expired"), board);
  }

  async function list({ group = source, searchText = searches[group] } = {}) {
    const current = ++generation;
    clearInterval(timer);
    await endReview();
    const active = () => current === generation;
    if (!active()) return;
    const canReadForwards = group === "external" && can("process_inbox");
    const forwardPath = "/content/inbox/telegram";
    const openFromList = (id) => open(id, true, () => list({ group }));
    const forwardForm = canReadForwards ? choiceForm("Добавить сообщение Telegram", [
      label("Ссылка на сообщение", fieldInput("url", "", { type: "url", required: true })),
    ], "Взять в работу", async (node) => {
      const item = await api(forwardPath, "POST", { url: field(node, "url") });
      if (item.draft_id) await openFromList(item.draft_id);
      else await list({ group: "external", searchText: "" });
      showStatus("Материал принят.");
    }) : null;
    const searchForm = form({ className: "editorial-search" });
    searchForm.append(label("Поиск по заголовку", fieldInput("search", searchText, { maxLength: 120 })),
      submitButton("Найти"));
    bindForm(searchForm, (node) => list({ group, searchText: field(node, "search") }));

    const board = element("div", undefined, { className: "editorial-board" });
    function postCard(item, approved) {
      const row = card(item.title || (approved ? "Пост без заголовка" : "Черновик без заголовка"));
      const info = [item.source_name || kinds[item.kind], languageName(item.language)].join(" · ");
      const badge = element("p", undefined, { className: "editorial-review-badge", hidden: true });
      badge.setAttribute("aria-live", "polite");
      badge.dataset.reviewId = item.id;
      row.append(badge, copy(info));
      if (item.editor_requested_at && !approved) row.append(copy("Передано редактору"));
      row.append(actions(button(approved ? "Открыть пост" : "Открыть черновик",
        () => openFromList(item.id))));
      return row;
    }
    function posts(title, approved, empty) {
      return pageList({
        title, key: `${group}-${approved}`, pages, path: "/content", active, empty, onPage: update,
        params: { source_group: group, release_approved: approved, ...(searchText ? { search: searchText } : {}) },
        render: (items) => items.map((item) => postCard(item, approved)),
      });
    }
    const drafts = posts("Черновики", false, "Черновиков пока нет.");
    const approved = posts("Согласованные посты", true, "Согласованных постов пока нет.");
    const left = postColumn("Черновики", "post-drafts", drafts.root);
    const right = postColumn("Согласованные посты", "approved-posts", approved.root);
    const pending = [drafts.load(), approved.load()];
    if (canReadForwards && !searchText) {
      const title = "Пересылки из Telegram";
      const forwards = pageList({
        title, key: "forwards", pages, path: forwardPath, params: { without_draft: true }, active,
        render: (items) => items.filter((item) => !item.draft_id).map((item) => {
          const row = card(item.source_name || "Пересылка из Telegram");
          row.append(copy(forwardStates[item.status]), copy(timeText(item.published_at)));
          if (item.url) row.append(externalLink(item.url));
          if (item.url && item.status !== "expired") row.append(textForm(
            "Написать свой комментарий", "Сохранить и проверить", profile, async (body) => {
              const draft = await api(`${forwardPath}/${encodeURIComponent(item.id)}/draft`, "POST", body);
              await openFromList(draft.id);
            },
          ));
          return row;
        }),
      });
      pending.push(forwards.load());
      const section = element("section", undefined, { className: "post-forwards" });
      section.append(element("h2", title), forwards.root, actions(button("Обновить пересылки", async () => {
        await Promise.all([forwards.load(), drafts.load()]);
        await update();
      })));
      left.append(section);
    }
    await Promise.all(pending);
    if (!active()) return;
    source = group;
    searches[group] = searchText;
    if (canReadForwards) left.append(externalSourceIntake(openFromList, profile, pages, intakeState, active));
    board.append(left, right);
    area.replaceChildren(tabs(group), ...(forwardForm ? [forwardForm] : []), searchForm, board);
    let updating = false;
    async function update() {
      if (updating || document.hidden || !active()) return;
      const badges = [...board.querySelectorAll("[data-review-id]")];
      if (!badges.length) return;
      updating = true;
      try {
        const presences = await presenceFor(badges.map((badge) => badge.dataset.reviewId));
        if (!active()) return;
        for (const badge of badges) showReviewPresence(badge, presences.get(badge.dataset.reviewId));
      } catch {
        // Retry without replacing the list or taking focus.
      } finally {
        updating = false;
      }
    }
    timer = setInterval(update, 5_000);
    await update();
  }

  const target = initialPost || new URLSearchParams(location.search).get("post");
  if (target) await open(target);
  else if (document.body.dataset.telegramForm) {
    const tab = new URLSearchParams(location.search).get("tab");
    if (tab === "feed") await feed();
    else if (tab === "expired") await expired();
    else await list();
  } else await list();
}

function externalSourceIntake(openDraft, profile, pages, state, active) {
  const area = element("div", undefined, { className: "source-materials-list stack" });
  area.setAttribute("aria-live", "polite");
  const panel = disclosure("Материалы из источников", area);
  const views = { editorial: "Отобранные материалы", manual: "Ручной разбор" };
  let generation = 0;

  async function load(view) {
    const current = ++generation;
    const visible = () => active() && current === generation && panel.isConnected;
    const items = pageList({
      title: views[view], key: view, pages, path: "/content/inbox", params: { view, kind: "external" },
      active: visible, empty: "Материалов пока нет.",
      render: (rows) => rows.map((item) => {
        const row = card(item.source_name);
        row.append(externalLink(item.url));
        if (item.selection_reason) row.append(copy(item.selection_reason));
        if (item.candidate_status === "pending") {
          const decide = async (decision) => {
            await api(`/content/inbox/${encodeURIComponent(item.id)}/decision`, "PUT", { decision });
            if (visible()) await items.load();
          };
          row.append(actions(button("Взять в работу", () => decide("accepted")), button("Отклонить", () => decide("rejected"))));
        } else {
          row.append(textForm("Написать комментарий", "Сохранить и проверить", profile, async (body, _node, key) => {
            const draft = await api("/content/from-source", "POST", { ...body, source_revision_id: item.id },
              { "Idempotency-Key": key });
            if (visible()) await openDraft(draft.id);
          }));
        }
        return row;
      }),
    });
    await items.load();
    if (!visible()) return;
    state.view = view;
    area.replaceChildren(actions(...Object.entries(views).map(([id, label]) => {
      const tab = button(label, () => load(id));
      tab.setAttribute("aria-pressed", String(id === view));
      return tab;
    })), items.root);
  }

  panel.addEventListener("toggle", () => {
    if (!active()) return;
    state.open = panel.open;
    if (panel.open && !area.childElementCount) void action(null, () => load(state.view));
  });
  panel.open = state.open;
  return panel;
}
