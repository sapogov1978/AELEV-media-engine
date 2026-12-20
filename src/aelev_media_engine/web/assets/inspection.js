import { api, bindForm, button, can, chip, element, externalLink, form, label, records, submitButton } from "./ui.js";
import { pageList } from "./pagination.js";

const states = {
  queued: "В очереди", running: "Выполняется", dead_letter: "Попытки исчерпаны", succeeded: "Завершено",
  retry: "Назначен повтор", expired: "Истёк срок выполнения", draft_created: "Создан черновик",
  pending: "Оригинал ожидает согласования", needs_editor: "Нужен новый замысел",
  author: "Автор готовит пост", review: "Литературный редактор проверяет текст",
  insufficient_evidence: "Недостаточно подтверждений для комментария",
  duplicate: "Повтор темы", quality_rejected: "После трёх версий пост не прошёл проверку",
  technical_only: "Техническое изменение", already_prepared: "Уже подготовлено", unconfirmed_impact: "Недостаточно фактов для отдельного поста",
  unavailable: "Материал недоступен", accepted: "Редактор принял", rejected: "Редактор отклонил",
};
const failures = {
  feed_html: "Сайт вернул HTML вместо ленты RSS или Atom", feed_xml: "Ошибка XML в ленте",
  handler_error: "Ошибка обработки", invalid_payload: "Некорректные данные задания",
  lease_expired: "Истёк срок выполнения", deferred: "Выполнение отложено",
};
const names = {
  "sources.refresh": "Чтение источника", "sources.prepare_revision": "Подготовка записи",
  "editorial.development_news": "Новость разработки", "editorial.reselect_development_news": "Повторный отбор новости",
  "editorial.external_preparation": "Подготовка внешнего поста",
  "editorial.selection": "Отбор внешнего материала", "editorial.translate": "Перевод",
  "editorial.fact_check": "Проверка фактов", "editorial.bot_digest": "Дайджест",
  "publication.automatic_delivery": "Публикация", "publication.control_delivery": "Контрольная отправка",
  "analytics.collect_metrics": "Сбор показателей", "operations.backup": "Резервное копирование",
  "system.database_probe": "Проверка базы", other: "Другое задание",
};

export const stamp = (value) => value ? new Date(value).toLocaleString("ru", {
  dateStyle: "medium", timeStyle: "short", timeZone: "UTC",
}) + " UTC" : "Нет данных";

export function jobMessage(state, error) {
  return [states[state] || state, failures[error] || error].filter(Boolean).join(" · ");
}

export function choices(name, options) {
  const select = element("select", undefined, { name });
  for (const [value, text] of Object.entries(options)) select.append(element("option", text, { value }));
  return select;
}

function row(title, subtitle, status) {
  const box = element("article", undefined, { className: "card stack" });
  const header = element("div", undefined, { className: "actions" });
  header.append(element("h3", title));
  if (status) header.append(chip(status, false));
  box.append(header, element("p", subtitle));
  return box;
}

// Каждая выдача сохраняет свои фильтры и номер страницы.
export function inspectionList({ title, path, fields = [], params = {}, render, empty = "Записей нет." }) {
  const panel = element("section", undefined, { className: "stack" });
  const filters = form({ className: "inspection-filters" });
  filters.append(...fields, submitButton(fields.length ? "Показать" : "Обновить"));
  const view = element("div");
  const pages = new Map();
  let request = 0;
  async function refresh() {
    const current = ++request;
    const query = { ...params };
    for (const [key, value] of new FormData(filters)) {
      if (value.trim()) query[key] = key === "on" ? value + "-01" : value.trim();
    }
    const result = pageList({
      title, path, pages, params: query, render: (items) => items.map(render), empty,
      active: () => current === request,
    });
    view.replaceChildren(element("p", "Загрузка…"));
    try {
      await result.load();
      if (current === request) view.replaceChildren(result.root);
    } catch (error) {
      if (current === request) view.replaceChildren(element("p", error.message, { className: "inline-error" }));
    }
  }
  bindForm(filters, refresh);
  panel.append(filters, view);
  return { panel, refresh };
}

const internal = { PUBLISH: "Отдельный пост", DIGEST: "В дайджест", MERGE: "Дополнить пост", SKIP: "Пропустить" };
const external = { recommended: "Оригинал для редактора", excluded: "Не отобрано" };

function storyQuality(quality) {
  const panel = element("details");
  const last = quality.reviews.at(-1);
  const score = last ? " · " + last.total + " из 100" : "";
  panel.append(element("summary", "Редакционное задание и оценка" + score));
  for (const [key, label] of Object.entries({
    assumption: "Что казалось верным", motivation: "Зачем понадобилось изменение",
    consequence: "Что мешало работе", gain: "Что получил проект", lesson: "Чем это полезно читателю",
  })) {
    panel.append(element("strong", label), element("p", quality.brief[key]));
  }
  panel.append(element("p", "Версий текста · " + quality.versions));
  for (const review of quality.reviews) {
    panel.append(element("strong", "Оценка · " + review.total + " из 100"));
    panel.append(element("p", [
      "Интерес " + review.interest, "Понятность " + review.clarity,
      "Практическая ценность " + review.usefulness, "Польза для проекта " + review.gain,
      "Стиль " + review.style, "Заголовок " + review.headline,
    ].join(" · ")));
    if (!review.supported) panel.append(element("p", "Есть неподтверждённые утверждения."));
    if (!review.advice_fits) panel.append(element("p", "Совет не решает исходную проблему."));
    panel.append(element("p", review.feedback));
  }
  if (quality.revision_note && quality.revision_note !== last?.feedback) {
    panel.append(element("p", quality.revision_note));
  }
  if (quality.evidence.length) panel.append(element("strong", "Утверждения и цитаты последней оценки"));
  for (const evidence of quality.evidence) {
    const link = externalLink(evidence.url);
    link.textContent = "Открыть источник";
    panel.append(element("p", evidence.claim), element("blockquote", evidence.quote), link);
  }
  return panel;
}

function selection(item) {
  const title = item.title || item.source;
  const heading = [item.title ? item.source : "", stamp(item.date), item.topic].filter(Boolean).join(" · ");
  const box = row(title, heading, internal[item.decision] || external[item.decision]);
  box.append(element("p", item.reason || "Для просмотра причины нужно разрешение источника."));
  if (item.result && !["digest", "merge", "skip"].includes(item.result)) {
    box.append(element("p", states[item.result] || item.result));
  }
  if (item.draft_id) box.append(element("a", item.decision === "MERGE" ? "Связанный пост" : "Открыть пост", {
    href: "/manage/posts?post=" + encodeURIComponent(item.draft_id),
  }));
  if (item.quality) box.append(storyQuality(item.quality));
  if (item.external_scores?.length) {
    box.append(element("p", "Оценки версий из 100 · " + item.external_scores.join(" → ")));
  }
  if (item.url) box.append(externalLink(item.url));
  if (item.policy_version) box.append(element("small", "Версия разрешений " + item.policy_version));
  return box;
}

export async function mountJournal() {
  const target = records();
  const sections = [];
  for (const [kind, title, options, hint] of [
    ["development", "Новости разработки", internal, "Дата относится к записи ченджлога. Решение дополнить пост не меняет его текст."],
    ["external", "Внешние источники", external, "Дата относится к обработке оригинала. Согласуйте оригинал в разделе «Посты»."],
  ]) {
    const list = inspectionList({
      title, path: "/content/selection-journal", params: { kind },
      fields: [label(kind === "external" ? "Результат сбора" : "Решение модели", choices("decision", { "": "Все решения", ...options })),
        label("Название источника", element("input", undefined, { name: "source", type: "search", maxLength: 300 }))],
      render: selection, empty: "Нет решений по этим условиям.",
    });
    const block = element("section", undefined, { className: "card stack" });
    block.append(element("h2", title), element("p", hint), list.panel);
    sections.push({ block, refresh: list.refresh });
  }
  target.replaceChildren(...sections.map(({ block }) => block));
  await Promise.all(sections.map(({ refresh }) => refresh()));
}

function job(item) {
  const box = row(item.backup_day ? "Копия за " + item.backup_day : names[item.kind] || item.kind,
    stamp(item.updated_at || item.finished_at), jobMessage(item.state, item.error));
  const count = item.number ? "Попытка " + item.number : "Попыток использовано " + item.attempts + " из " + item.max_attempts;
  box.append(element("p", count));
  if (item.current_state) box.append(element("p", "Текущее состояние задания · " + jobMessage(item.current_state)));
  if (item.expired) box.append(element("p", "Истёк срок выполнения. Задание ожидает восстановления."));
  if (item.state === "queued") box.append(element("p", "Доступно с " + stamp(item.available_at)));
  box.append(element("small", "Задание " + (item.id || item.job_id)));
  return box;
}

export async function mountSystem() {
  const section = element("section", undefined, { className: "card stack" });
  const figures = element("div", undefined, { className: "inspection-figures" });
  const backup = element("p");
  const lists = [];
  async function summary() {
    const data = await api("/system");
    figures.replaceChildren(...[
      ["Готовы к запуску", data.ready], ["Выполняются", data.running],
      ["Срок истёк", data.expired], ["Попытки исчерпаны", data.failed],
    ].map(([text, value]) => {
      const item = element("div", text);
      item.prepend(element("strong", String(value)));
      return item;
    }));
    backup.textContent = "Копия за " + data.backup_day + " UTC " +
      (data.backup_complete ? "создана." : "не подтверждена.") +
      (data.last_backup ? " Последняя успешная копия · " + stamp(data.last_backup) : "");
  }
  section.append(element("h2", "Очередь и резервные копии"), figures, backup,
    button("Обновить состояние", () => Promise.all([summary(), ...lists.map((list) => list.refresh())])));
  records().replaceChildren(section);
  function add(title, path, fields, render = job, params = {}) {
    const list = inspectionList({ title, path, fields, params, render });
    const details = element("details", undefined, { className: "card" });
    details.append(element("summary", title), list.panel);
    details.addEventListener("toggle", () => {
      if (details.open && !lists.includes(list)) {
        lists.push(list);
        void list.refresh();
      }
    });
    records().append(details);
  }
  function jobField() {
    return label("Идентификатор задания", element("input", undefined, {
      type: "search", name: "job_id", placeholder: "UUID",
      pattern: "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
    }));
  }
  add("Ошибки попыток", "/system/errors", [jobField()]);
  add("Задания", "/system/jobs", [label("Состояние", choices("state", {
    "": "Все задания", queued: "В очереди", running: "Выполняются", dead_letter: "Попытки исчерпаны", succeeded: "Завершены",
  })), label("Группа", choices("group", {
    all: "Все группы", ready: "Готовы к запуску", expired: "Срок истёк", backups: "Резервные копии",
  })), jobField()]);
  add("Резервные копии", "/system/jobs", [], job, { group: "backups" });
  if (can("manage_settings")) add("Аудит", "/system/audit",
    [label("Логин или действие", element("input", undefined, { type: "search", name: "search", maxLength: 100 }))],
    (entry) => row(entry.action, stamp(entry.occurred_at) + " · Объект " + entry.subject_id, entry.login || "Система"));
  await summary();
}
