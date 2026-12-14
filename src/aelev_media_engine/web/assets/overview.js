import { localList } from "./pagination.js";
import { api, element } from "./ui.js";

const number = new Intl.NumberFormat("ru");
const stages = {
  destinations: "Ждут выбора площадок",
  waiting: "Ждут отправки",
  sending: "Отправляются или ждут подтверждения",
  review: "Требуют внимания",
};

function breakdown(title, rows) {
  const details = element("details");
  details.append(element("summary", title));
  const sources = localList({
    title, render: (page) => {
      const list = element("ul");
      for (const [name, value] of page) {
        const item = element("li");
        item.append(element("strong", name), " · ", value);
        list.append(item);
      }
      return [list];
    },
  });
  sources.show(rows);
  details.append(sources.root);
  return details;
}

function queueRows(counts) {
  return Object.entries(stages)
    .filter(([stage]) => counts[stage])
    .map(([stage, label]) => [label, number.format(counts[stage])]);
}

async function loadQueue() {
  const area = document.querySelector("#overview-queue");
  try {
    const queue = await api("/overview/queue");
    const total = Object.values(queue.counts).reduce((sum, count) => sum + count, 0);
    area.replaceChildren(element("p", `В очереди: ${number.format(total)}`, { className: "overview-total" }));
    if (queue.paused) area.append(element("p", "Выпуск на паузе."));
    for (const [label, count] of queueRows(queue.counts)) {
      area.append(element("p", `${label}: ${count}`));
    }
    if (queue.sources.length) area.append(breakdown("По источникам", queue.sources.map((source) => [
      source.name, queueRows(source.counts).map(([label, count]) => `${label.toLowerCase()}: ${count}`).join(", "),
    ])));
  } catch (error) {
    area.textContent = error.message;
  }
}

function audienceCount(data) {
  if (data.subscribers === null) return "Нет данных";
  return number.format(data.subscribers);
}

function audienceTable(platforms) {
  const table = element("table");
  table.createTHead().insertRow().append(
    element("th", "Площадка", { scope: "col" }),
    element("th", "Подписчики", { scope: "col" }),
  );
  const body = table.createTBody();
  for (const platform of platforms) {
    body.insertRow().append(
      element("th", platform.name, { scope: "row" }),
      element("td", audienceCount(platform)),
    );
  }
  const wrapper = element("div", undefined, { className: "report-table audience-table" });
  wrapper.append(table);
  return wrapper;
}

function audienceByPlatform(platforms) {
  const details = element("details");
  const list = localList({ title: "По площадкам", render: (rows) => [audienceTable(rows)] });
  list.show(platforms);
  details.append(element("summary", "По площадкам"), list.root);
  return details;
}

async function loadAudience() {
  const area = document.querySelector("#overview-audience");
  try {
    const audience = await api("/overview/audience");
    if (audience.channels === 0) {
      area.textContent = "Нет подключённых каналов.";
      return;
    }
    area.replaceChildren(
      element("p", audienceCount(audience), { className: "overview-total" }),
      audienceByPlatform(audience.platforms),
    );
    if (audience.checked_at) {
      const updated = new Date(audience.checked_at).toLocaleString("ru", { dateStyle: "short", timeStyle: "short" });
      area.append(element("p", `Проверено: ${updated}`));
    }
    if (audience.subscribers !== null && audience.platforms.length > 1) {
      area.append(element("p", "Сумма подписок на каналы. Человек может быть подписан на несколько каналов."));
    }
  } catch (error) {
    area.textContent = error.message;
  }
}

export async function mountOverview() {
  await Promise.all([loadQueue(), loadAudience()]);
}
