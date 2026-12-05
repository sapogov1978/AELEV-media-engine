import { api, bindForm, button, element, externalLink, languages } from "./ui.js";

const metricNames = {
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
const pageSize = 20;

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

function separateValues(totals, format) {
  if (totals.length === 0) return "Недоступно";
  const entries = element("div");
  for (const total of totals) {
    const item = element("div");
    item.append(
      format(total),
      element("small", `${total.source} · ${total.basis} · v${total.schema_version}`),
    );
    entries.append(item);
  }
  return entries;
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
    element("h2", dimension === "language" ? languages[group.label] ?? group.label : group.label),
    element("p", `Публикации: ${integer.format(group.publications)} · Выпуски: ${integer.format(group.deliveries)}`),
    table(["Показатель", "Значение", "Доступно для выпусков"], Object.entries(metricNames)
      .map(([name, label]) => {
        const metric = group.metrics[name];
        return [
          label,
          separateValues(metric.totals, (total) => (
            `${integer.format(total.value)} · выпусков ${integer.format(total.deliveries)}`
          )),
          coverage(metric, group.deliveries),
        ];
      })),
  );
  const formatRate = (rate) => (
    `${percent.format(rate.ratio)} · ${integer.format(rate.numerator)} / ${integer.format(rate.denominator)} показов`
  );
  card.append(table(["Доля", "Значение"], [
    ["Переходы (CTR)", separateValues(group.ctr, formatRate)],
    ["Вовлечённость", separateValues(group.engagement, formatRate)],
  ]));
  return card;
}

function timeLabel(value) {
  return element("time", `${moment.format(new Date(value))} UTC`, { dateTime: value });
}

function measurement(snapshot) {
  const card = element("section", undefined, { className: "report-measurement" });
  const heading = element("h3");
  heading.append("Замер ", timeLabel(snapshot.measured_at));
  const rows = Object.entries(metricNames).map(([name, label]) => {
    const reading = snapshot.metrics[name];
    const value = reading?.value;
    return [
      label,
      value !== null && value !== undefined
        ? integer.format(value)
        : reasons[reading?.reason] ?? reasons.not_reported,
    ];
  });
  card.append(
    heading,
    element("p", `Источник замера: ${snapshot.source} · v${snapshot.schema_version}`),
    table(["Показатель", "Значение или причина пропуска"], rows),
  );
  return card;
}

async function pages(container, path, render, empty) {
  const items = element("div");
  let offset = 0;
  const load = async () => {
    const result = await api(`${path}?limit=${pageSize}&offset=${offset}`);
    if (offset === 0 && result.length === 0) {
      items.append(element("p", empty, { className: "empty" }));
    }
    items.append(...result.map(render));
    offset += result.length;
    next.hidden = result.length < pageSize;
  };
  const next = button("Показать ещё", load, "report-page");
  await load();
  container.append(items, next);
}

function publicationCard(publication) {
  const card = element("article", undefined, { className: "card report-card stack" });
  const summary = element("p");
  const language = languages[publication.language] ?? publication.language;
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
    await pages(
      snapshots,
      `/analytics/publications/${encodeURIComponent(publication.attempt_id)}/snapshots`,
      measurement,
      "Для этой публикации ещё нет замеров.",
    );
    reveal.remove();
  });
  snapshots.append(reveal);
  card.append(snapshots);
  return card;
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
      groups.replaceChildren(...report.groups.map((group) => reportGroup(group, report.group_by)));
      if (!report.groups.length) {
        groups.append(element("p", "За этот период публикаций нет.", { className: "empty" }));
      }
    } catch (error) {
      period.textContent = "";
      throw error;
    } finally {
      groups.removeAttribute("aria-busy");
    }
  };
  bindForm(filters, loadReport);
  submit.disabled = true;
  await Promise.all([
    loadReport().finally(() => { submit.disabled = false; }),
    pages(
      document.querySelector("#publication-history"),
      "/analytics/publications",
      publicationCard,
      "Подтверждённых публикаций пока нет.",
    ),
  ]);
}
