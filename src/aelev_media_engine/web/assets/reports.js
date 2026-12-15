import { choices, stamp, inspectionList } from "./inspection.js";
import { localList, pageList } from "./pagination.js";
import { api, bindForm, button, element, externalLink, label, languageName } from "./ui.js";

const metricNames = {
  views: "Просмотры",
  impressions: "Показы",
  reach: "Охват",
  reactions: "Реакции",
  comments: "Комментарии",
  shares: "Пересылки",
  clicks: "Переходы по ссылке",
  audience_change: "Изменение аудитории",
};
const reasons = {
  unsupported: "Интеграция не поддерживает показатель",
  not_reported: "Площадка не предоставила значение",
  access_denied: "Нет доступа к показателю",
  temporarily_unavailable: "Показатель временно недоступен",
  unverified_link: "Переходы по ссылке не подтверждены",
  not_collected: "Замеров пока нет",
};
const integer = new Intl.NumberFormat("ru");
const percent = new Intl.NumberFormat("ru", { style: "percent", maximumFractionDigits: 2 });
const day = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeZone: "UTC" });
const moment = new Intl.DateTimeFormat("ru", {
  dateStyle: "medium", timeStyle: "short", timeZone: "UTC",
});

function table(headers, rows) {
  const box = element("div", undefined, { className: "report-table", tabIndex: 0 });
  const grid = element("table");
  const headings = element("tr");
  headings.append(...headers.map((header) => element("th", header, { scope: "col" })));
  const head = element("thead");
  head.append(headings);
  const body = element("tbody");
  for (const [label, ...values] of rows) {
    const row = element("tr");
    row.append(element("th", label, { scope: "row" }));
    for (const value of values) {
      const cell = element("td");
      cell.append(value);
      row.append(cell);
    }
    body.append(row);
  }
  grid.append(head, body);
  box.append(grid);
  return box;
}

function metricSource(source, schemaVersion, basis) {
  if (source.endsWith(".public_post")) return "Публичная страница поста";
  return [source, basis, `v${schemaVersion}`].filter(Boolean).join(" · ");
}

function separateValues(totals, format) {
  if (totals.length === 0) return "Недоступно";
  const entries = element("div");
  for (const total of totals) {
    const item = element("div");
    const source = metricSource(total.source, total.schema_version, total.basis);
    item.append(format(total), element("small", source));
    entries.append(item);
  }
  return entries;
}

function metricValue(value, basis) {
  const count = integer.format(value);
  return basis === "post_views_rounded" ? `≈${count}` : count;
}

function showMetrics(card, headers, measured, missing) {
  if (measured.length) card.append(table(headers, measured));
  else card.append(element("p", "Замеров по публикациям пока нет."));
  if (missing.length) {
    const details = element("details");
    details.append(element("summary", "Показатели без данных"), table(headers, missing));
    card.append(details);
  }
}

function coverage(metric, deliveries) {
  const cell = element("div");
  cell.append(document.createTextNode(
    `${integer.format(metric.available)} из ${integer.format(deliveries)}`,
  ));
  for (const [reason, count] of Object.entries(metric.reasons)) {
    cell.append(element("small", `${reasons[reason] ?? "Другая причина"} · ${integer.format(count)}`));
  }
  return cell;
}

function reportGroup(group, dimension) {
  const card = element("section", undefined, { className: "card report-card" });
  card.append(
    element("h2", dimension === "language" ? languageName(group.label) ?? group.label : group.label),
    element("p", `Публикации: ${integer.format(group.publications)} · Выпуски: ${integer.format(group.deliveries)}`),
  );
  const measured = [];
  const missing = [];
  for (const [name, label] of Object.entries(metricNames)) {
    const metric = group.metrics[name];
    const rows = metric.available ? measured : missing;
    rows.push([
      label,
      separateValues(metric.totals, (total) => (
        `${metricValue(total.value, total.basis)} · выпусков ${integer.format(total.deliveries)}`
      )),
      coverage(metric, group.deliveries),
    ]);
  }
  showMetrics(card, ["Показатель", "Значение", "Доступно для выпусков"], measured, missing);
  const formatRate = (rate) => (
    `${percent.format(rate.ratio)} · ${integer.format(rate.numerator)} / ${integer.format(rate.denominator)} показов`
  );
  const rates = [
    ["Переходы (CTR)", group.ctr],
    ["Вовлечённость", group.engagement],
  ].filter(([, values]) => values.length);
  if (rates.length) {
    card.append(table(["Доля", "Значение"], rates.map(([label, values]) => [
      label, separateValues(values, formatRate),
    ])));
  }
  return card;
}

function timeLabel(value) {
  return element("time", `${moment.format(new Date(value))} UTC`, { dateTime: value });
}

function measurement(snapshot) {
  const card = element("section", undefined, { className: "report-measurement" });
  const heading = element("h3");
  heading.append("Замер ", timeLabel(snapshot.measured_at));
  const measured = [];
  const missing = [];
  for (const [name, label] of Object.entries(metricNames)) {
    const reading = snapshot.metrics[name];
    if (reading?.value !== null && reading?.value !== undefined) {
      measured.push([label, metricValue(reading.value, reading.basis)]);
    } else {
      missing.push([label, reasons[reading?.reason] ?? reasons.not_reported]);
    }
  }
  const source = metricSource(snapshot.source, snapshot.schema_version);
  card.append(heading, element("p", source));
  showMetrics(card, ["Показатель", "Значение или причина пропуска"], measured, missing);
  return card;
}

function publicationCard(publication, pages) {
  const card = element("article", undefined, { className: "card report-card stack" });
  const summary = element("p");
  const language = languageName(publication.language) ?? publication.language;
  summary.append(`${publication.platform_name} · ${language} · `, timeLabel(publication.confirmed_at));
  card.append(element("h3", publication.title ?? "Публикация без заголовка"), summary);
  if (publication.topic || publication.tags.length) {
    card.append(element("p", [publication.topic, ...publication.tags].filter(Boolean).join(" · ")));
  }
  if (publication.source_url) {
    const source = element("p");
    source.append("Исходный материал ", externalLink(publication.source_url));
    card.append(source);
  }
  const snapshots = element("div");
  const reveal = button("Показать замеры", async () => {
    const history = pageList({
      title: `Замеры · ${publication.title || publication.platform_name}`,
      path: `/analytics/publications/${encodeURIComponent(publication.attempt_id)}/snapshots`,
      pages, render: (rows) => rows.map(measurement),
      empty: "Для этой публикации ещё нет замеров.",
    });
    await history.load();
    snapshots.replaceChildren(history.root);
  });
  snapshots.append(reveal);
  card.append(snapshots);
  return card;
}

async function loadAiSpending() {
  const report = await api("/analytics/ai-spending");
  const budget = Number(report.monthly_budget_usd);
  const spent = Number(report.estimated_spending_usd);
  document.querySelector("#ai-spending").append(spendingDetails());
  const usd = new Intl.NumberFormat("ru", {
    style: "currency", currency: "USD", maximumFractionDigits: 6,
  });
  const parts = [spent || !report.unpriced_calls
    ? `Оценка расходов — ${usd.format(spent)}.`
    : "Оценка расходов недоступна."];
  if (budget > 0) parts.push(`Бюджет — ${usd.format(budget)}.`);
  if (budget > 0 && spent > budget) parts.push("Бюджет превышен.");
  if (report.unpriced_calls) parts.push(`Запросов без оценки стоимости — ${report.unpriced_calls}.`);
  document.querySelector("#ai-spending-value").textContent = parts.join(" ");
  document.querySelector("#ai-spending").hidden = false;
}

export async function mountReports() {
  const filters = document.querySelector("#report-filters");
  const groups = document.querySelector("#report-groups");
  const period = document.querySelector("#report-period");
  const submit = filters.querySelector("button");
  const loadReport = async () => {
    const query = new URLSearchParams(new FormData(filters));
    if (!query.get("on")) query.delete("on");
    groups.replaceChildren();
    period.textContent = "Загрузка отчёта…";
    groups.setAttribute("aria-busy", "true");
    try {
      const report = await api(`/analytics/reports?${query}`);
      const last = new Date(Date.parse(report.until_date) - 86_400_000);
      period.textContent = `${day.format(new Date(report.from_date))} — ${day.format(last)} · ${report.timezone}`;
      const results = localList({
        title: "Группы отчёта", empty: "За этот период публикаций нет.",
        render: (rows) => rows.map((group) => reportGroup(group, report.group_by)),
      });
      results.show(report.groups);
      groups.replaceChildren(results.root);
    } catch (error) {
      period.textContent = "";
      throw error;
    } finally {
      groups.removeAttribute("aria-busy");
    }
  };
  bindForm(filters, loadReport);
  const pages = new Map();
  const history = pageList({
    title: "История публикаций", path: "/analytics/publications", pages,
    render: (rows) => rows.map((publication) => publicationCard(publication, pages)),
    empty: "Подтверждённых публикаций пока нет.",
  });
  document.querySelector("#publication-history").replaceChildren(history.root);
  submit.disabled = true;
  await Promise.all([
    loadAiSpending(),
    loadReport().finally(() => { submit.disabled = false; }),
    history.load(),
  ]);
}

function spendingDetails() {
  const panel = element("details");
  panel.append(element("summary", "Детализация расходов"));
  const month = element("input", undefined, { name: "on", type: "month", required: true, value: new Date().toISOString().slice(0, 7) });
  const money = new Intl.NumberFormat("ru", { style: "currency", currency: "USD", maximumFractionDigits: 6 });
  const tasks = {
    development_news: "Новости разработки", selection: "Отбор", translation: "Перевод",
    shortening: "Сокращение", evidence: "Поиск доказательств", fact_check: "Проверка фактов",
    forward_comment: "Комментарий",
  };
  const details = inspectionList({
    title: "Детализация расходов", path: "/analytics/ai-spending/details",
    fields: [label("Месяц по UTC", month),
      label("Группировка", choices("group_by", { model: "По моделям и задачам", day: "По дням", call: "Отдельные запросы" })),
      label("Модель", element("input", undefined, { name: "model", type: "search", maxLength: 128 })),
      label("Код задачи", element("input", undefined, { name: "task", type: "search", maxLength: 64 }))],
    render(item) {
      const card = element("article", undefined, { className: "card stack" });
      const text = tasks[item.task] ? tasks[item.task] + " · " + item.task : item.task;
      const date = item.started_at ? stamp(item.started_at) : item.day;
      card.append(element("h3", [date, text, item.model, item.prompt_version].filter(Boolean).join(" · ")),
        element("p", "Запросов " + integer.format(item.calls) + " · Входных токенов " + integer.format(item.input_tokens) +
          " · Выходных токенов " + integer.format(item.output_tokens)));
      const cost = [];
      if (item.calls > item.unpriced + item.cancelled + item.pending || item.actual_microusd)
        cost.push("Расходы " + money.format(item.actual_microusd / 1000000));
      if (item.pending) cost.push("Ожидают ответа " + item.pending);
      if (item.reserved_microusd) cost.push("Резерв " + money.format(item.reserved_microusd / 1000000));
      if (item.unpriced) cost.push("Без оценки стоимости " + item.unpriced);
      if (item.cancelled) cost.push("Отменено " + item.cancelled);
      card.append(element("p", cost.join(" · ")));
      return card;
    },
  });
  panel.append(details.panel);
  panel.addEventListener("toggle", () => {
    if (panel.open) void details.refresh();
  });
  return panel;
}
