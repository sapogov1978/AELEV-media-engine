import {
  api, bindForm, button, chip, element, externalLink, form, label, languageName, records, showStatus,
  submitButton,
} from "./ui.js";

const analyticsAccess = {
  public: "Публичные данные. Отдельный доступ не нужен.",
  publication: "Использует доступ к публикации.",
  separate: "Нужен отдельный доступ для статистики.",
  unavailable: "Адаптер пока не собирает эти данные.",
};
const savedCredentialHint = "Сохранен в базе, не отображается по соображениям безопасности";

function adapterAnalytics(adapter) {
  const panel = element("details", undefined, { className: "access" });
  panel.append(element("summary", "Сбор статистики"));
  if (!adapter.analytics?.length) {
    panel.append(element("p", "В адаптере нет описания статистики."));
    return panel;
  }
  const entries = element("dl");
  for (const item of adapter.analytics) {
    const access = [analyticsAccess[item.access], item.details].filter(Boolean).join(" ");
    entries.append(element("dt", item.label), element("dd", access));
  }
  panel.append(entries);
  return panel;
}

function accessInputs(title, schema) {
  const panel = element("details", undefined, { className: "access" });
  panel.append(element("summary", title));
  const analytics = element("fieldset");
  analytics.append(element("legend", "Доступ для статистики"));
  const fields = new Map();
  for (const field of schema) {
    const input = element("input", undefined, {
      type: field.secret ? "password" : "text", autocomplete: "off",
    });
    fields.set(field.name, { ...field, input, saved: false });
    const group = field.purpose === "analytics" ? analytics : panel;
    group.append(label(field.label, input));
  }
  if (analytics.childElementCount > 1) panel.append(analytics);
  return { panel, fields };
}

function showCredentialHints(fields, saved) {
  for (const [name, field] of fields) {
    field.saved = saved.includes(name);
    if (!field.secret) continue;
    field.input.placeholder = field.saved ? savedCredentialHint : (field.placeholder ?? "");
    field.input.title = field.input.placeholder;
  }
}

function savedCredentialFields(schema, configured, names) {
  if (!configured) return [];
  return names ?? schema.filter((field) => field.required && field.purpose !== "analytics")
    .map((field) => field.name);
}

function accessValues(fields) {
  const entered = [...fields.entries()].filter(([, field]) => field.input.value !== "");
  if (!entered.length) return undefined;
  const configuringAnalytics = entered.some(([, field]) => field.purpose === "analytics");
  for (const field of fields.values()) {
    if (field.required && !field.saved && !field.input.value
        && (field.purpose !== "analytics" || configuringAnalytics)) {
      throw new Error(`Заполните поле «${field.label}».`);
    }
  }
  return Object.fromEntries(entered.map(([name, field]) => [name, field.input.value]));
}

function destinationFields(language, destination, openRoute) {
  const group = element("fieldset", undefined, { className: "destination stack" });
  const url = element("input", undefined, {
    type: "url", value: destination?.url ?? "", maxLength: 2048,
  });
  const enabled = element("input", undefined, {
    type: "checkbox", checked: destination?.enabled ?? false,
  });
  url.required = enabled.checked;
  enabled.addEventListener("change", () => { url.required = enabled.checked; });
  group.append(
    element("legend", languageName(language)),
    label("Адрес аккаунта", url),
    label("Назначение включено", enabled),
  );
  if (destination) {
    const status = element("div", undefined, { className: "actions" });
    status.append(chip(destination.credentials_configured ? "Доступ настроен" : "Доступ не задан",
      destination.credentials_configured));
    if (destination.control_route_id) {
      status.append(button("Проверить маршрут", () => openRoute(destination.control_route_id)));
    }
    group.append(status);
  }
  const access = element("div");
  group.append(access);
  return { group, url, enabled, access, language, destination, fields: new Map(), saved: [] };
}

function platformForm(platform, adapters, refresh, workingLanguages, openRoute) {
  const node = form();
  const common = element("div");
  const analytics = element("div");
  let commonFields = new Map();
  const name = element("input", undefined, {
    value: platform?.name ?? "", maxLength: 300, required: true,
  });
  const enabled = element("input", undefined, {
    type: "checkbox", checked: platform?.enabled ?? true,
  });
  const select = element("select");
  select.append(new Option("Автоматически", ""));
  for (const adapter of adapters) select.append(new Option(adapter.display_name ?? adapter.key, adapter.key));
  if (platform?.adapter && !adapters.some((adapter) => adapter.key === platform.adapter)) {
    select.append(new Option(`${platform.adapter} (нет в реестре)`, platform.adapter));
  }
  select.value = platform?.adapter ?? "";
  const accountLanguages = platform ? platform.destinations.map((item) => item.language) : workingLanguages;
  const accounts = accountLanguages.map((language) => destinationFields(
    language, platform?.destinations.find((item) => item.language === language), openRoute,
  ));
  const mode = element("fieldset", undefined, { className: "credential-mode" });
  mode.append(element("legend", "Доступ к площадке"));
  for (const [value, title] of [
    ["shared", "Один доступ для всех языков"],
    ["separate", "Отдельный доступ для каждого языка"],
  ]) {
    const option = element("input", undefined, {
      type: "radio", name: "credential-mode", value,
      checked: value === (platform?.credential_mode ?? "shared"),
    });
    const group = element("label");
    group.append(option, title);
    mode.append(group);
  }
  const selectedMode = () => mode.querySelector("input:checked").value;
  const modeNote = element("p", "После смены режима нужно настроить доступ заново.", { hidden: true });
  mode.append(modeNote);

  function initializeAccess() {
    const selected = adapters.find((adapter) => adapter.key === select.value);
    const schema = selected?.fields ?? [];
    analytics.replaceChildren(...(selected ? [adapterAnalytics(selected)] : []));
    common.replaceChildren();
    commonFields = new Map();
    for (const account of accounts) {
      account.access.replaceChildren();
      account.fields = new Map();
      account.saved = [];
    }
    mode.hidden = !schema.length;
    if (mode.hidden) return;
    const sameScope = selected.key === platform?.adapter && selectedMode() === platform?.credential_mode;
    modeNote.hidden = selectedMode() === platform?.credential_mode
      || !(platform?.shared_credentials_configured
        || platform?.destinations.some((item) => item.credentials_configured));
    if (selectedMode() === "shared") {
      const shared = accessInputs("Общие данные доступа", schema);
      commonFields = shared.fields;
      showCredentialHints(commonFields, savedCredentialFields(
        schema, sameScope && platform.shared_credentials_configured, platform?.shared_credential_fields,
      ));
      common.append(shared.panel);
      return;
    }
    for (const account of accounts) {
      const access = accessInputs("Данные доступа для этого назначения", schema);
      account.fields = access.fields;
      account.saved = savedCredentialFields(
        schema, sameScope && account.destination?.credentials_configured, account.destination?.credential_fields,
      );
      showCredentialHints(account.fields, account.url.value.trim() === account.destination?.url ? account.saved : []);
      account.access.append(access.panel);
    }
  }

  select.addEventListener("change", initializeAccess);
  mode.addEventListener("change", initializeAccess);
  for (const account of accounts) {
    account.url.addEventListener("input", () => {
      showCredentialHints(
        account.fields, account.url.value.trim() === account.destination?.url ? account.saved : [],
      );
    });
  }
  initializeAccess();
  const metadata = element("div", undefined, { className: "fields" });
  metadata.append(label("Название площадки", name), label("Адаптер", select));
  const destinations = element("div", undefined, { className: "destinations" });
  destinations.append(...accounts.map((account) => account.group));
  const actions = element("div", undefined, { className: "actions" });
  actions.append(submitButton(platform ? "Сохранить площадку" : "Добавить"));
  node.append(metadata, label("Площадка включена", enabled), analytics, mode, common, destinations, actions);
  bindForm(node, async () => {
    const payload = {
      name: name.value.trim(),
      enabled: enabled.checked,
      credential_mode: mode.hidden ? undefined : selectedMode(),
      credentials: accessValues(commonFields),
      destinations: accounts.map((account) => ({
        language: account.language,
        url: account.url.value.trim() || null,
        enabled: account.enabled.checked,
        credentials: accessValues(account.fields),
      })),
    };
    if (platform) {
      payload.expected_version = platform.version;
      if (select.value !== (platform.adapter ?? "")) payload.adapter = select.value || null;
      await api(`/channels/${encodeURIComponent(platform.id)}`, "PUT", payload);
    } else {
      payload.adapter = select.value || null;
      await api("/channels", "POST", payload);
      node.reset();
      for (const account of accounts) account.url.required = account.enabled.checked;
      initializeAccess();
    }
    await refresh();
    showStatus(platform ? "Площадка обновлена." : "Площадка добавлена.");
  });
  return node;
}

const controlStates = {
  reserved: "Готовится к отправке",
  accepted: "Площадка приняла пост",
  unknown: "Результат неизвестен",
  published: "Пост опубликован",
  absent: "Площадка не подтвердила публикацию",
};
const localTime = new Intl.DateTimeFormat("ru", { dateStyle: "short", timeStyle: "short" });

function controlContent(title, text) {
  const article = element("div", undefined, { className: "stack" });
  if (title) article.append(element("strong", title));
  article.append(element("p", text, { className: "editorial-copy" }));
  return article;
}

function controlPreview(container, path, route, reload) {
  const controls = form();
  const title = element("input", undefined, { maxLength: 300 });
  const text = element("textarea", undefined, { required: true, maxLength: 32000, rows: 4 });
  const date = element("input", undefined, { type: "datetime-local" });
  const zone = localTime.resolvedOptions().timeZone;
  controls.append(
    label("Заголовок", title),
    label("Текст контрольного поста", text),
    label(`Время (${zone})`, date),
    element("p", "Оставьте время пустым для отправки при первой возможности."),
    submitButton("Предпросмотр контрольного поста"),
  );
  bindForm(controls, () => {
    const value = text.value.trim();
    if (!value) throw new Error("Введите текст контрольного поста.");
    const scheduled = date.value ? new Date(date.value) : new Date();
    if (!Number.isFinite(scheduled.getTime()) || (date.value && scheduled <= new Date())) {
      throw new Error("Укажите время в будущем.");
    }
    const payload = {
      expected_route_token: route.route_token,
      scheduled_at: scheduled.toISOString(),
      title: title.value.trim() || null,
      text: value,
    };
    const preview = element("section", undefined, { className: "stack" });
    preview.append(
      element("h3", "Предпросмотр контрольного поста"),
      externalLink(route.destination_url),
      element("p", date.value ? localTime.format(scheduled) : "При первой возможности"),
      controlContent(payload.title, payload.text),
      button("Согласовать контрольный пост", async () => {
        await api(`${path}/approvals`, "POST", payload);
        await reload();
        showStatus("Контрольный пост поставлен в очередь.");
      }, "primary"),
      button("Вернуться к тексту", () => preview.replaceWith(controls)),
    );
    controls.replaceWith(preview);
  });
  container.append(controls);
}

function controlResult(container, path, route, approval, availability, reload) {
  const status = approval.revoked_at ? "Согласование отозвано" :
    controlStates[approval.attempt_state] ??
      (approval.job_state === "dead_letter" ? "Отправка завершилась ошибкой" : "Задача ждёт отправки");
  container.append(
    element("p", status),
    element("p", localTime.format(new Date(approval.scheduled_at))),
    controlContent(approval.title, approval.text),
  );
  if (!route.current || approval.revoked_at) return;
  const approvalPath = `${path}/approvals/${encodeURIComponent(approval.id)}`;
  if (!approval.attempt_state) {
    container.append(button("Отозвать согласование", async () => {
      await api(approvalPath, "DELETE");
      await reload();
    }));
  }
  if (!availability.adapter_available) return;
  if (approval.attempt_state === "accepted" && availability.editor_confirms) {
    container.append(button("Подтвердить, что пост виден", async () => {
      await api(`${approvalPath}/confirm`, "POST");
      await reload();
    }));
  } else if (
    !availability.editor_confirms && ["accepted", "unknown", "reserved"].includes(approval.attempt_state)
    && !["queued", "running"].includes(approval.job_state)
  ) {
    container.append(button("Сверить результат", async () => {
      await api(`${approvalPath}/reconcile`, "POST");
      await reload();
    }));
  }
}

async function openControlRoute(host, routeId) {
  const path = `/channels/control-routes/${encodeURIComponent(routeId)}`;
  async function reload() {
    const panel = await api(`${path}/panel`);
    const { route, approval } = panel;
    host.hidden = false;
    host.replaceChildren(
      element("h3", `Контрольный пост · ${languageName(route.language)}`),
      externalLink(route.destination_url),
    );
    if (!route.current) host.append(element("p", "Откройте актуальный маршрут площадки."));
    else if (route.qualified_at) host.append(element("p", "Маршрут прошёл проверку."));
    else if (!panel.adapter_available) host.append(element("p", "Адаптер пока недоступен."));
    else if (!approval) controlPreview(host, path, route, reload);
    if (approval) controlResult(host, path, route, approval, panel, reload);
    host.append(button("Обновить маршрут", reload), button("Закрыть маршрут", () => {
      host.replaceChildren();
      host.hidden = true;
    }));
  }
  await reload();
  host.focus();
}

export async function mountPlatforms() {
  await Promise.all([showPlatforms(), refreshRequests()]);
}

async function showPlatforms() {
  const add = document.querySelector("#add-platform");
  const [catalog, profile] = await Promise.all([
    api("/channels/adapters").then((adapters) => {
      showAdapters(adapters);
      return adapters;
    }).catch((error) => {
      document.querySelector("#adapter-catalog").textContent = error.message;
      throw error;
    }),
    api("/content/languages"),
  ]);
  const refresh = () => Promise.all([listPlatforms(), refreshRequests()]);
  add.append(platformForm(null, catalog, refresh, profile.languages));
  await listPlatforms();

  async function listPlatforms() {
    const platforms = await api("/channels");
    records().replaceChildren(...platforms.map((platform) => {
      const card = element("details", undefined, { id: `platform-${platform.id}`, className: "card" });
      card.open = location.hash === `#${card.id}` || new URLSearchParams(location.search).get("platform") === platform.id;
      const summary = element("summary");
      const adapter = catalog.find((item) => item.key === platform.adapter);
      summary.append(
        element("span", platform.name),
        chip(platform.enabled ? "Включена" : "Выключена", platform.enabled),
        chip(adapter?.display_name || platform.adapter || "Адаптер не выбран", Boolean(adapter)),
      );
      const control = element("section", undefined, {
        className: "stack", hidden: true, tabIndex: -1,
      });
      card.append(
        summary, platformForm(platform, catalog, refresh, profile.languages,
          (route) => openControlRoute(control, route)),
        control,
      );
      return card;
    }));
    if (!platforms.length) {
      records().append(element("p", "Площадок пока нет.", { className: "empty" }));
    }
  }
}

async function showRequests() {
  const area = document.querySelector("#adapter-requests");
  const requests = await api("/channels/adapter-requests");
  area.replaceChildren(...requests.map((request) => {
    const card = element("article", undefined, { className: "adapter-request stack" });
    const destinations = element("dl");
    for (const destination of request.destinations) {
      const address = element("dd");
      address.append(externalLink(destination.url));
      destinations.append(element("dt", languageName(destination.language)), address);
    }
    const heading = element("h3");
    const link = element("a", request.name, { href: `#platform-${request.platform_id}` });
    link.addEventListener("click", () => {
      const platform = document.getElementById(`platform-${request.platform_id}`);
      if (platform) {
        platform.open = true;
        platform.querySelector("summary").focus();
      }
    });
    heading.append(link);
    card.append(heading);
    if (request.destinations.length) card.append(destinations);
    else card.append(element("p", "Назначения выключены."));
    return card;
  }));
  if (!requests.length) {
    area.replaceChildren(element("p", "Заявок на адаптеры нет."));
  }
}

function showAdapters(catalog) {
  const area = document.querySelector("#adapter-catalog");
  if (!catalog.length) {
    area.replaceChildren(element("p", "Готовых адаптеров пока нет."));
    return;
  }
  area.replaceChildren(...catalog.map((adapter) => {
    const card = element("article", undefined, { className: "adapter-request stack" });
    card.append(element("h3", adapter.display_name ?? adapter.key), adapterAnalytics(adapter));
    return card;
  }));
}

function refreshRequests() {
  return showRequests().catch((error) => {
    document.querySelector("#adapter-requests").textContent = error.message;
  });
}
