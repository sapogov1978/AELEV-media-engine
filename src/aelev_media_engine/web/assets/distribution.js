import { deliveryPanel } from "./deliveries.js";
import { choices, inspectionList } from "./inspection.js";
import { localList } from "./pagination.js";
import { action, api, bindForm, button, element, externalLink, form, label, languageName, records, showStatus, submitButton } from "./ui.js";

const labels = {
  pending: "Ждёт отправки", queued: "В очереди", running: "Отправляем", reserved: "Готовится",
  started: "Отправка началась", accepted: "Площадка приняла запрос", published: "Опубликовано",
  absent: "Площадка не нашла пост", cancelled: "Отменено", unknown: "Результат неизвестен",
  failed: "Ошибка отправки", succeeded: "Проверка завершена",
};
const blockers = {
  image_required: "Ждёт фото", cover_required: "Ждёт обложки новостей разработки",
  approval_stale: "Требуется новое согласование", automatic_route_unavailable: "Ждёт готового маршрута",
  choose_destinations: "Ждёт выбора площадок", development_head_pending: "Ждёт более ранней новости",
  development_import_pending: "Ждёт импорта ченджлога", duplicate_destinations: "Проверьте адреса площадок",
  expired: "Срок публикации прошёл", expires_before_slot: "Срок пройдёт до ближайшего выпуска",
  external_rank_pending: "Ждёт оценки", external_selection_pending: "Ждёт отбора на выпуск",
  material_language_required: "Укажите язык материала", missing_source_date: "Нужна дата оригинала",
  paused: "Выпуск на паузе", quota_unavailable: "Ждёт свободного места в плане",
  review_pending: "Ждёт согласования текстов", preparing_texts: "Подготовка текстов к выпуску",
  source_not_current: "Источник изменился",
  source_unavailable: "Источник недоступен", unavailable_platforms: "Площадка недоступна",
};
const kinds = { own: "Свой пост", external: "Внешний материал", development: "Новость разработки" };
const timing = { started: "Выпуск начался", scheduled: "В расписании", forecast: "Прогноз" };

export function timeText(value, timeZone) {
  if (!value) return "";
  return new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short", timeZone }).format(new Date(value));
}

const datetimeFields = {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
};

function dateParts(formatter, stamp) {
  const parts = Object.fromEntries(formatter.formatToParts(stamp).map(({ type, value }) => [type, Number(value)]));
  return Date.UTC(parts.year, parts.month - 1, parts.day, parts.hour, parts.minute);
}

export function editorialInstant(value, timeZone) {
  if (!value) return null;
  const local = Date.parse(value + "Z");
  const formatter = new Intl.DateTimeFormat("en-GB", { ...datetimeFields, timeZone });
  const day = 86400000;
  const offsets = new Set([local - day, local, local + day].map((stamp) => dateParts(formatter, stamp) - stamp));
  const matches = [...offsets].map((offset) => local - offset)
    .filter((stamp) => dateParts(formatter, stamp) === local);
  if (matches.length !== 1) throw new Error("Выберите другое время. В этот час меняется часовой пояс.");
  return new Date(matches[0]).toISOString();
}

function card(title) {
  const section = element("section", undefined, { className: "card stack" });
  section.append(element("h2", title));
  return section;
}

function checkedInput(name, value, props) {
  return element("input", undefined, { name, value, ...props });
}

function planEntry(item, timeZone, refresh) {
  const card = element("article", undefined, { className: "stack" });
  const title = item.title || item.destinations.find((target) => target.title)?.title || kinds[item.kind];
  const status = blockers[item.blocker] || timing[item.timing];
  card.append(element("h3", title));
  if (status) card.append(element("p", status));
  if (item.external_plan?.ranking) {
    const rating = item.external_plan.ranking;
    card.append(element("p", `Оценка ${item.external_plan.score}/30 · трендовость ${rating.trend}, важность ${rating.importance}, интерес ${rating.interest}`));
    card.append(element("p", rating.reason));
  }
  if (item.scheduled_at) card.append(element("p", timeText(item.scheduled_at, timeZone)));
  for (const account of item.destinations) {
    card.append(element("p", `${account.platform} · ${languageName(account.language)} · ${account.rejection_message ? "Не опубликовано · " + account.rejection_message : labels[account.state] || ""}`));
    if (account.publication_url) card.append(externalLink(account.publication_url));
    if (account.confirmation) {
      const target = `${account.platform} · ${languageName(account.language)}`;
      card.append(element("p", "Откройте канал и проверьте, появился ли пост."), externalLink(account.url),
        button(`Подтвердить публикацию · ${languageName(account.language)}`, async () => {
          if (!window.confirm(`Пост «${account.title || title}» виден в канале «${target}»?`)) return;
          await api(`/distribution/${item.draft_id}/automatic/${account.confirmation.intent_id}/confirm`, "POST",
            { attempt_id: account.attempt_id, send_number: account.confirmation.send_number });
          await refresh();
          showStatus(`Публикация подтверждена. ${target}`);
        }));
    }
  }
  if (document.body.dataset.telegramForm) {
    card.append(button("Открыть пост", async () => {
      const { mountEditorial } = await import("./editorial.js");
      document.body.dataset.page = "posts";
      document.querySelector("h1").textContent = "Посты";
      await mountEditorial(item.draft_id);
    }));
  } else {
    card.append(element("a", "Открыть пост", {
      href: `/manage/posts?post=${encodeURIComponent(item.draft_id)}`,
    }));
  }
  if (item.approval_id) card.append(deliveryPanel(item, timeZone, refresh, editorialInstant));
  return card;
}

function schedules(zone, refresh) {
  const panel = element("details", undefined, { className: "card" });
  const list = inspectionList({
    title: "Расписания всех площадок", path: "/distribution/schedules",
    fields: [label("Вид поста", choices("kind", { "": "Все", ...kinds })),
      label("Заголовок", element("input", undefined, { type: "search", name: "search", maxLength: 120 }))],
    render(item) {
      const box = card(item.title || kinds[item.kind]);
      box.append(element("p", kinds[item.kind] + " · " + (item.scheduled_at ? timeText(item.scheduled_at, zone) + " · " + zone : "Суточная очередь")),
        deliveryPanel(item, zone, refresh, editorialInstant),
        element("a", "Открыть пост", { href: "/manage/posts?post=" + encodeURIComponent(item.draft_id) }));
      return box;
    },
  });
  panel.append(element("summary", "Расписания всех площадок"), list.panel);
  panel.addEventListener("toggle", () => { if (panel.open) void list.refresh(); });
  return { panel, refresh: () => panel.open && list.refresh() };
}

export async function mountDistribution(selectedId = "", firstDay = "") {
  const [platforms, pauseState, quota, developmentQuota] = await Promise.all([
    api("/content/media-plan/platforms"), api("/distribution/pause"), api("/distribution/external-quota"), api("/distribution/development-quota"),
  ]);
  const picker = element("section", undefined, { className: "card stack" });
  const select = element("select", undefined, { name: "platform", disabled: !platforms.length });
  select.append(element("option", "Выберите площадку", { value: "" }));
  for (const platform of platforms) select.append(element("option", platform.name, { value: platform.id }));
  select.value = platforms.some((p) => p.id === selectedId) ? selectedId : "";
  picker.append(label("Площадка публикации", select));
  if (!platforms.length) picker.append(element("p", "Пока нет подключённых площадок с адаптером публикации."));
  const calendar = element("div", undefined, { className: "stack" });
  const date = element("input", undefined, { type: "date", value: firstDay, min: "0002-01-01", max: "9998-12-31" });
  const period = form({ className: "inspection-filters" });
  period.append(label("Начало периода", date), submitButton("Показать период"), button("Сегодня", () => {
    date.value = "";
    return openPlan();
  }));
  picker.append(period);
  bindForm(period, openPlan);
  const refresh = () => mountDistribution(select.value, date.value);
  const update = async () => { await Promise.all([openPlan(), all?.refresh()]); };
  const all = document.body.dataset.telegramForm ? null : schedules(quota.timezone, update);
  const settings = card("Общие настройки выпуска редакции");
  const pause = element("details");
  pause.append(element("summary", pauseState.paused ? "Возобновить выпуск" : "Приостановить выпуск"),
    button("Подтвердить", async () => {
      const snapshot = new URLSearchParams({ expected_paused: pauseState.paused });
      await api(`/distribution/pause?${snapshot}`, "PUT", { paused: !pauseState.paused });
      await refresh();
    }));
  const quotaForm = form();
  quotaForm.append(
    label("Внешних публикаций в сутки", checkedInput("limit", quota.daily_limit, { type: "number", min: 0, required: true })),
    label("Часовой пояс", checkedInput("timezone", quota.timezone, { required: true, maxLength: 128 })),
    submitButton("Сохранить"),
  );
  bindForm(quotaForm, async (current) => {
    const data = new FormData(current);
    const snapshot = new URLSearchParams({
      expected_daily_limit: quota.daily_limit, expected_timezone: quota.timezone,
    });
    await api(`/distribution/external-quota?${snapshot}`, "PUT", {
      daily_limit: Number(data.get("limit")), timezone: String(data.get("timezone")).trim(),
    });
    await refresh();
    showStatus("Настройки сохранены.");
  });
  const developmentForm = form();
  developmentForm.append(
    label("Новостей разработки в сутки на каждой площадке", checkedInput("limit", developmentQuota.daily_limit,
      { type: "number", min: 0, max: 2147483647, required: true })),
    submitButton("Сохранить лимит новостей разработки"),
  );
  bindForm(developmentForm, async (current) => {
    await api("/distribution/development-quota", "PUT", {
      daily_limit: Number(new FormData(current).get("limit")), expected_limit: developmentQuota.daily_limit,
    });
    await refresh();
    showStatus("Лимит новостей разработки сохранён.");
  });
  settings.append(element("p", pauseState.paused ? "Выпуск приостановлен." : "Выпуск активен."),
    pause, developmentForm, element("p", `Сегодня вышло ${quota.used} из ${quota.daily_limit} внешних постов.`), quotaForm);
  let latestRequest = 0;
  async function openPlan() {
    const requestNumber = ++latestRequest;
    const id = select.value;
    calendar.replaceChildren();
    if (!id) return;
    try {
      const query = new URLSearchParams({ platform_id: id });
      if (date.value) query.set("start_date", date.value);
      const plan = await api("/content/media-plan?" + query);
      if (requestNumber === latestRequest && calendar.isConnected) {
        const navigation = element("div", undefined, { className: "actions" });
        const days = plan.days;
        function move(delta) {
          const start = new Date(days[0].date + "T00:00:00Z");
          start.setUTCDate(start.getUTCDate() + days.length * delta);
          if (start.getUTCFullYear() < 2 || start.getUTCFullYear() > 9998) throw new Error("Дата вне диапазона.");
          date.value = start.toISOString().slice(0, 10);
          return openPlan();
        }
        if (days.length) {
          date.value = days[0].date;
          navigation.append(button("Предыдущий период", () => move(-1)),
            element("strong", days[0].date + " — " + days.at(-1).date), button("Следующий период", () => move(1)));
        }
        navigation.append(button("Обновить медиаплан", update));
        calendar.replaceChildren(navigation, ...planSections(plan, update));
      }
    } catch (error) {
      if (requestNumber === latestRequest && calendar.isConnected) {
        calendar.replaceChildren(button("Загрузить медиаплан повторно", openPlan));
        throw error;
      }
    }
  }
  select.addEventListener("change", () => action(null, openPlan));
  records().replaceChildren(picker, calendar, ...(all ? [all.panel] : []), settings);
  await openPlan();
}

function planSections(plan, refresh) {
  const sections = [];
  const dates = card(`Медиаплан · ${plan.platform.name}`);
  dates.append(element("p", `Часовой пояс редакции · ${plan.timezone}`));
  if (plan.waiting_for_retry) {
    dates.append(element("p", `Языковых версий для повторной отправки: ${plan.waiting_for_retry}.`),
      button("Повторить отклонённые отправки", async () => {
        if (!window.confirm("Повторить отклонённые отправки на площадке «" + plan.platform.name + "»?")) return;
        const count = await api(`/distribution/platforms/${plan.platform.id}/retry-rejected`, "POST");
        await refresh();
        showStatus(count ? `Готовы к повторной отправке: ${count}.` : "Отправки уже ожидают обработки.");
      }));
  }
  const calendar = localList({ title: "Дни медиаплана" });
  calendar.show(plan.days.map((day) => {
    const date = new Date(day.date + "T00:00:00Z");
    const group = element("section", undefined, { className: "stack" });
    group.append(element("h3", new Intl.DateTimeFormat("ru", { dateStyle: "long", timeZone: "UTC" }).format(date)));
    for (const [title, quota] of [["Новости разработки", day.development], ["Внешние посты", day.external]]) {
      if (quota) group.append(element("p", title + " · Лимит " + quota.limit + " · Использовано " + quota.used + " · Прогноз " + quota.forecast));
    }
    if (!day.entries.length) group.append(element("p", "Публикаций нет."));
    else {
      const entries = localList({ title: `Публикации за ${day.date}` });
      entries.show(day.entries.map((item) => planEntry(item, plan.timezone, refresh)));
      group.append(entries.root);
    }
    return group;
  }));
  dates.append(calendar.root);
  sections.push(dates);
  if (plan.unscheduled.length) {
    const waiting = card("Ожидают даты выпуска");
    const entries = localList({ title: "Ожидают даты выпуска" });
    entries.show(plan.unscheduled.map((item) => planEntry(item, plan.timezone, refresh)));
    waiting.append(entries.root);
    sections.push(waiting);
  }
  return sections;
}
