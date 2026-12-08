import { action, api, bindForm, button, element, externalLink, form, label, languageName, records, showStatus, submitButton } from "./ui.js";

const labels = {
  pending: "Ждёт отправки", queued: "В очереди", running: "Отправляем", reserved: "Готовится",
  started: "Отправка началась", accepted: "Площадка приняла запрос", published: "Опубликовано",
  absent: "Площадка не нашла пост", cancelled: "Отменено", unknown: "Результат неизвестен",
  failed: "Ошибка отправки", succeeded: "Проверка завершена",
};
const blockers = {
  approval_stale: "Требуется новое согласование", automatic_route_unavailable: "Ждёт готового маршрута",
  choose_destinations: "Ждёт выбора площадок", development_head_pending: "Ждёт более ранней новости",
  development_import_pending: "Ждёт импорта ченджлога", duplicate_destinations: "Проверьте адреса площадок",
  expired: "Срок публикации прошёл", expires_before_slot: "Срок пройдёт до ближайшего выпуска",
  external_rank_pending: "Ждёт оценки", external_selection_pending: "Ждёт отбора на выпуск",
  material_language_required: "Укажите язык материала", missing_source_date: "Нужна дата оригинала",
  paused: "Выпуск на паузе", quota_unavailable: "Ждёт свободного места в плане",
  review_pending: "Ждёт согласования текстов", source_not_current: "Источник изменился",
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

function localValue(value, timeZone) {
  if (!value) return "";
  const formatter = new Intl.DateTimeFormat("en-GB", { ...datetimeFields, timeZone });
  return new Date(dateParts(formatter, new Date(value))).toISOString().slice(0, 16);
}

function card(title) {
  const section = element("section", undefined, { className: "card stack" });
  section.append(element("h2", title));
  return section;
}

function checkedInput(name, value, props) {
  return element("input", undefined, { name, value, ...props });
}

function cancelControl(path, schedule, destinationId, refresh) {
  const route = `${path}/destinations/${encodeURIComponent(destinationId)}/automatic`;
  const snapshot = new URLSearchParams({ expected_approval_id: schedule.approval_id });
  const confirm = element("details");
  confirm.append(element("summary", "Отменить отправку"), button("Подтвердить отмену", async () => {
    await api(`${route}?${snapshot}`, "DELETE");
    await refresh();
  }));
  return confirm;
}

export async function deliveryDetails(draftId, refresh, allowTime = false, timeZone) {
  const path = `/distribution/${encodeURIComponent(draftId)}`;
  const [schedule, deliveries] = await Promise.all([
    api(`${path}/schedule`).catch((error) => {
      if (error.status === 404) return null;
      throw error;
    }),
    api(`${path}/automatic`),
  ]);
  const panel = card("Отправка по площадкам");
  if (schedule?.scheduled_at) panel.append(element("p", timeText(schedule.scheduled_at, timeZone)));
  if (!deliveries.length && !schedule?.destinations.length && !schedule?.automatic_targets.length) {
    panel.append(element("p", "Отправок пока нет."));
  }
  if (schedule?.approval_current && allowTime && timeZone) {
    const node = form();
    node.append(label(`Дата и время · ${timeZone}`, checkedInput("time", localValue(schedule.scheduled_at, timeZone),
      { type: "datetime-local", required: true })), submitButton("Перенести выпуск"));
    bindForm(node, async (current) => {
      await api(`${path}/schedule`, "PUT", {
        approval_id: schedule.approval_id,
        scheduled_at: editorialInstant(new FormData(current).get("time"), timeZone),
      });
      await refresh();
    });
    panel.append(node);
  }
  const targets = schedule?.automatic_targets || [];
  const currentDelivery = (entry) => entry.approval_id === schedule?.approval_id;
  for (const target of targets) {
    if (deliveries.some((entry) => currentDelivery(entry) && entry.destination_id === target.destination_id)) continue;
    const row = element("div", undefined, { className: "stack" });
    row.append(element("h3", `${target.platform_name} · ${languageName(target.language)}`),
      externalLink(target.url), element("p", labels.pending));
    if (schedule.approval_current) row.append(cancelControl(path, schedule, target.destination_id, refresh));
    panel.append(row);
  }
  for (const item of deliveries) {
    const state = item.cancelled_at ? "cancelled" : item.attempt_state || item.job_state || "pending";
    const row = element("div", undefined, { className: "stack" });
    const target = currentDelivery(item)
      ? targets.find((candidate) => candidate.destination_id === item.destination_id)
      : null;
    row.append(element("h3", target ? `${target.platform_name} · ${languageName(target.language)}` : "Прежняя отправка"),
      externalLink(item.destination_url),
      element("p", labels[state] || "Ожидает результата"));
    if (target && schedule.approval_current && !item.cancelled_at && !item.attempt_id) {
      row.append(cancelControl(path, schedule, item.destination_id, refresh));
    }
    if (state === "published" && item.provider_reference?.startsWith("https://")) {
      row.append(externalLink(item.provider_reference));
    }
    if (item.can_reconcile) {
      const reconcile = async (url) => {
        await api(`${path}/automatic/${encodeURIComponent(item.intent_id)}/reconcile`, "POST",
          url ? { publication_url: url } : {});
        await refresh();
      };
      if (item.can_verify_link) {
        const node = form();
        node.append(label("Адрес опубликованного поста, если вы его нашли",
          checkedInput("url", "", { type: "url", placeholder: "https://" })), submitButton("Сверить отправку"));
        bindForm(node, (current) => reconcile(String(new FormData(current).get("url")).trim()));
        row.append(node);
      } else {
        row.append(button("Сверить отправку", () => reconcile()));
      }
    }
    panel.append(row);
  }
  return panel;
}

function planEntry(item, timeZone) {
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
    card.append(element("p", `${account.platform} · ${languageName(account.language)} · ${labels[account.state] || ""}`));
    if (account.publication_url) card.append(externalLink(account.publication_url));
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
  return card;
}

export async function mountDistribution(selectedId = "") {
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
  const refresh = () => mountDistribution(select.value);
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
      const plan = await api(`/content/media-plan?${new URLSearchParams({ platform_id: id })}`);
      if (requestNumber === latestRequest && calendar.isConnected) {
        calendar.replaceChildren(...planSections(plan), button("Обновить медиаплан", openPlan));
      }
    } catch (error) {
      if (requestNumber === latestRequest && calendar.isConnected) {
        calendar.replaceChildren(button("Загрузить медиаплан повторно", openPlan));
        throw error;
      }
    }
  }
  select.addEventListener("change", () => action(null, openPlan));
  records().replaceChildren(picker, calendar, settings);
  await openPlan();
}

function planSections(plan) {
  const sections = [];
  const dates = card(`Медиаплан · ${plan.platform.name}`);
  dates.append(element("p", `Часовой пояс редакции · ${plan.timezone}`));
  for (const day of plan.days) {
    const date = new Date(day.date + "T00:00:00Z");
    const group = element("section", undefined, { className: "stack" });
    group.append(element("h3", new Intl.DateTimeFormat("ru", { dateStyle: "long", timeZone: "UTC" }).format(date)));
    if (!day.entries.length) group.append(element("p", "Публикаций нет."));
    for (const item of day.entries) group.append(planEntry(item, plan.timezone));
    dates.append(group);
  }
  sections.push(dates);
  if (plan.unscheduled.length) {
    const waiting = card("Ожидают даты выпуска");
    for (const item of plan.unscheduled) waiting.append(planEntry(item, plan.timezone));
    sections.push(waiting);
  }
  return sections;
}
