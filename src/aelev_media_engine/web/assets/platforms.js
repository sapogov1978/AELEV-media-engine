import { localList } from "./pagination.js";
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
let fieldHintId = 0;

function renderField(container, input, field) {
  input.placeholder = field.placeholder ?? "";
  input.removeAttribute("aria-describedby");
  container.replaceChildren(label(field.label, input));
  if (field.description) {
    const hint = element("small", field.description, {
      id: `platform-hint-${++fieldHintId}`, className: "field-hint",
    });
    input.setAttribute("aria-describedby", hint.id);
    container.append(hint);
  }
}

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
    const row = element("div");
    renderField(row, input, field);
    group.append(row);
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

function controlBadge(routeId, confirmed) {
  const badge = chip(confirmed ? "Контрольная публикация подтверждена" : "Ожидает контрольной публикации", confirmed);
  badge.id = `control-badge-${routeId}`;
  return badge;
}

function destinationFields(language, destination, openRoute) {
  const group = element("fieldset", undefined, { className: "destination stack" });
  const address = element("div");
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
    address,
    label("Назначение включено", enabled),
  );
  if (destination) {
    const status = element("div", undefined, { className: "actions" });
    status.append(chip(destination.credentials_configured ? "Доступ настроен" : "Доступ не задан",
      destination.credentials_configured));
    if (destination.control_route_id) {
      status.append(controlBadge(destination.control_route_id, Boolean(destination.qualified_at)));
      status.append(button("Проверить маршрут", () => openRoute(destination.control_route_id)));
    }
    group.append(status);
  }
  const access = element("div");
  group.append(access);
  return { group, address, url, enabled, access, language, destination, fields: new Map(), saved: [] };
}

function browserAccess(adapter, platform, language, configured, canConnect, savedSettings) {
  const settings = adapter.browser_authorization;
  const panel = element("details", undefined, { className: "access" });
  panel.append(element("summary", configured ? "Обновить доступ" : "Подключить аккаунт"));
  if (!canConnect) {
    panel.append(element("p", "Сохраните площадку с включённым адресом аккаунта. Затем подключите доступ в её настройках."));
    return panel;
  }
  const callbackURL = new URL(settings.callback_path, location.origin);
  if (callbackURL.origin !== location.origin) {
    const panelLink = externalLink(new URL("/manage/settings/platforms", callbackURL.origin).href);
    panelLink.textContent = "Открыть панель по адресу установки";
    panel.append(element("p", "Для подключения используйте основной адрес вашей редакции."), panelLink);
    return panel;
  }
  const consoleLink = externalLink(settings.developer_url);
  consoleLink.textContent = "Открыть кабинет разработчика";
  const callback = element("input", undefined, {
    value: callbackURL.href, readOnly: true,
  });
  callback.addEventListener("focus", () => callback.select());
  panel.append(element("p", settings.instructions), consoleLink, label("Адрес возврата (Callback URI)", callback));
  const fields = new Map();
  for (const key of settings.client_fields) {
    const field = adapter.fields.find((item) => item.name === key);
    const input = element("input", undefined, { type: field.secret ? "password" : "text", autocomplete: "off" });
    fields.set(key, { field, input });
    panel.append(label(field.label, input));
  }
  panel.append(button(`Подключить через ${adapter.display_name}`, async () => {
    if (!savedSettings()) throw new Error("Сначала сохраните изменения площадки.");
    const payload = { platform_id: platform.id, expected_version: platform.version, language };
    for (const [name, { field, input }] of fields) {
      if (!input.value && field.required) throw new Error(`Заполните поле «${field.label}».`);
      if (input.value) payload[name] = input.value.trim();
    }
    const result = await api(settings.start_path, "POST", payload);
    const destination = new URL(result.authorization_url);
    const allowed = new URL(settings.authorize_url);
    if (destination.protocol !== "https:" || destination.origin !== allowed.origin
        || destination.pathname !== allowed.pathname || destination.username || destination.password) {
      throw new Error("Сервер вернул неизвестный адрес авторизации.");
    }
    window.location.assign(destination.href);
  }));
  return panel;
}

function deviceAccess(adapter, platform, language, configured, canConnect, savedSettings, refresh) {
  const settings = adapter.device_link;
  const panel = element("details", undefined, { className: "access" });
  panel.append(element("summary", configured ? "Обновить привязку устройства" : "Подключить устройство"));
  if (!canConnect) {
    panel.append(element("p", "Включите языковое назначение, введите адрес канала и сохраните площадку."));
    return panel;
  }
  const status = element("p", undefined, { role: "status", hidden: true });
  const qr = element("canvas", undefined, { className: "device-link-qr", hidden: true });
  qr.setAttribute("role", "img");
  qr.setAttribute("aria-label", "QR-код для привязки устройства");
  let timer, run = 0, displayed;
  const active = (current) => panel.isConnected && panel.open && run === current;
  function clearQR() {
    qr.hidden = true;
    qr.width = 0;
    qr.height = 0;
    displayed = undefined;
  }
  function show(message) {
    status.hidden = !message;
    if (status.textContent !== message) status.textContent = message;
  }
  function end(message) {
    run++;
    clearTimeout(timer);
    clearQR();
    start.hidden = false;
    show(message);
  }
  async function draw(value, current) {
    if (!/^data:image\/png;base64,[a-z0-9+/]+={0,2}$/i.test(value ?? "")) {
      throw new Error("Не удалось открыть QR-код. Запросите новый код.");
    }
    if (value === displayed) return;
    const bytes = Uint8Array.from(atob(value.split(",", 2)[1]), (character) => character.charCodeAt(0));
    const image = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
    try {
      if (!active(current)) return;
      qr.width = image.width;
      qr.height = image.height;
      qr.getContext("2d").drawImage(image, 0, 0);
      qr.hidden = false;
      displayed = value;
    } finally {
      image.close();
    }
  }
  async function poll(payload, current) {
    if (!active(current)) return;
    try {
      if (!document.hidden) {
        const result = await api(settings.status_path, "POST", payload);
        if (!active(current)) return;
        if (result.status === "linked") {
          end("Устройство подключено. Проверьте маршрут для отправки постов.");
          history.replaceState(null, "", `#platform-${platform.id}`);
          try {
            await refresh();
            showStatus("Устройство подключено. Проверьте маршрут для отправки постов.");
          } catch {
            showStatus("Устройство подключено. Обновите страницу, чтобы увидеть маршрут.");
          }
          return;
        }
        if (result.status === "failed") {
          end(result.message || "Не удалось подключить устройство. Повторите попытку.");
          return;
        }
        if (result.status === "qr") {
          await draw(result.qr, current);
          if (!active(current)) return;
          show("Отсканируйте QR-код. Система проверит подключение автоматически.");
        } else {
          clearQR();
          show("Загружаем QR-код…");
        }
      }
      timer = setTimeout(() => void poll(payload, current), 2500);
    } catch (error) {
      if (active(current)) end(error.message);
    }
  }
  const start = button("Показать QR-код", async () => {
    if (!savedSettings()) throw new Error("Сначала сохраните изменения площадки.");
    const current = ++run;
    const payload = { platform_id: platform.id, expected_version: platform.version, language };
    show("Загружаем QR-код…");
    try {
      const result = await api(settings.start_path, "POST", payload);
      if (!active(current)) return;
      start.hidden = true;
      void poll({ ...payload, attempt: result.attempt }, current);
    } catch (error) {
      if (active(current)) end(error.message);
    }
  });
  panel.addEventListener("toggle", () => { if (!panel.open) end(""); });
  panel.append(element("p", settings.instructions), status, qr, start);
  return panel;
}

function platformAccess(adapter, platform, language, configured, canConnect, savedSettings, refresh) {
  const target = language ? platform?.destinations.find((item) => item.language === language)?.id : "shared";
  const section = platform && target ? `platform-${platform.id}/access-${target}` : "";
  if (!adapter.device_link && document.body.dataset.telegramForm && section) {
    const link = externalLink(new URL(`/manage/settings/platforms#${section}`, location.origin).href);
    link.textContent = `Подключить через ${adapter.display_name}`;
    return link;
  }
  const panel = adapter.device_link
    ? deviceAccess(adapter, platform, language, configured, canConnect, savedSettings, refresh)
    : browserAccess(adapter, platform, language, configured, canConnect, savedSettings);
  const query = new URLSearchParams(location.search);
  if (section && (location.hash === "#" + section
      || (query.get("platform") === platform.id && query.get("access") === target))) {
    panel.open = true;
    requestAnimationFrame(() => { if (panel.isConnected) panel.scrollIntoView({ block: "center" }); });
  }
  return panel;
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
      renderField(account.address, account.url, selected?.destination_field ?? { label: "Адрес аккаунта" });
      account.access.replaceChildren();
      account.fields = new Map();
      account.saved = [];
    }
    mode.hidden = !schema.length && !selected?.device_link;
    if (mode.hidden) return;
    const sameScope = selected.key === platform?.adapter && selectedMode() === platform?.credential_mode;
    modeNote.hidden = selectedMode() === platform?.credential_mode
      || !(platform?.shared_credentials_configured
        || platform?.destinations.some((item) => item.credentials_configured));
    if (selected.browser_authorization || selected.device_link) {
      const savedSettings = () => sameScope && name.value.trim() === platform.name
        && enabled.checked === platform.enabled && accounts.every((account) =>
          (account.url.value.trim() || null) === account.destination.url
          && account.enabled.checked === account.destination.enabled);
      if (selectedMode() === "shared") {
        common.append(platformAccess(selected, platform, null, sameScope && platform.shared_credentials_configured,
          sameScope && platform.destinations.some((item) => item.enabled), savedSettings, refresh));
      } else {
        for (const account of accounts) {
          account.access.append(platformAccess(selected, platform, account.language,
            sameScope && account.destination.credentials_configured, sameScope && account.destination.enabled,
            savedSettings, refresh));
        }
      }
      return;
    }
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
  if (platform) {
    const error = element("p", "", { className: "status", role: "alert", hidden: true });
    error.dataset.error = "true";
    node.append(error);
    actions.append(button("Удалить площадку", async () => {
      if (!window.confirm(
        `Удалить площадку «${platform.name}» из редакции?\n\n`
        + "Приложение отменит запланированные отправки на эту площадку на всех языках. "
        + "Каналы и опубликованные посты сохранятся.",
      )) return;
      error.hidden = true;
      try {
        await api(`/channels/${encodeURIComponent(platform.id)}?version=${platform.version}`, "DELETE");
      } catch (reason) {
        error.textContent = reason.message;
        error.hidden = false;
        return;
      }
      const url = new URL(location.href);
      if (url.hash.split("/")[0] === `#platform-${platform.id}`) url.hash = "";
      if (url.searchParams.get("platform") === platform.id) url.searchParams.delete("platform");
      history.replaceState(history.state, "", url);
      await refresh();
      showStatus(`Площадка «${platform.name}» удалена.`);
    }, "quiet danger"));
  }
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

function controlStatus({ route, approval, adapter_available, editor_confirms }) {
  if (approval.revoked_at) return "Согласование отозвано.";
  if (approval.attempt_state === "published") return "Контрольный пост опубликован.";
  if (approval.rejection_message) return approval.rejection_message;
  if (!route.current) return "Настройки аккаунта изменились. Откройте проверку текущего аккаунта.";
  if (!adapter_available) return "Адаптер недоступен. Проверьте его подключение в настройках площадки.";
  if (approval.attempt_state === "absent") return "Площадка не подтвердила публикацию. Проверьте аккаунт и настройки доступа.";
  if (approval.attempt_state === "accepted" && editor_confirms) {
    return "Площадка приняла пост. Откройте канал и подтвердите, что пост виден.";
  }
  if (approval.job_state === "dead_letter" || !["running", "queued"].includes(approval.job_state)) {
    return approval.attempt_state
      ? "Автоматическая проверка завершилась без подтверждения. Проверьте пост в канале."
      : "Обработчик не выполнил отправку. Обратитесь к администратору.";
  }
  if (approval.attempt_state === "accepted") return "Площадка приняла пост. Система проверяет публикацию в канале. Не удаляйте пост до подтверждения.";
  if (approval.attempt_state === "unknown") return "Результат отправки неизвестен. Откройте аккаунт и проверьте, появился ли пост. Повторная отправка может создать дубль.";
  if (approval.job_state === "running") return "Обработчик выполняет отправку. Действий от вас не требуется.";
  if (approval.attempt_state === "reserved") return "Система проверит результат начатой отправки.";
  if (new Date(approval.scheduled_at).getTime() > Date.now()) {
    return "Пост запланирован. Отправка начнётся после указанного времени. Действий от вас не требуется.";
  }
  return "Запрос на отправку принят. Действий от вас не требуется.";
}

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
    element("p", "Оставьте время пустым, чтобы начать отправку сразу после согласования."),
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
      scheduled_at: date.value ? scheduled.toISOString() : null,
      title: title.value.trim() || null,
      text: value,
    };
    const preview = element("section", undefined, { className: "stack" });
    preview.append(
      element("h3", "Предпросмотр контрольного поста"),
      externalLink(route.destination_url),
      element("p", date.value ? localTime.format(scheduled) : "Сразу после согласования"),
      controlContent(payload.title, payload.text),
      button(date.value ? "Согласовать на выбранное время" : "Согласовать и отправить сейчас", async () => {
        showStatus(payload.scheduled_at ? "Сохраняем время отправки…" : "Запускаем отправку…");
        await api(`${path}/approvals`, "POST", payload);
        await reload();
        showStatus(payload.scheduled_at ? "Время отправки сохранено." : "Запрос на немедленную отправку принят.");
      }, "primary"),
      button("Вернуться к тексту", () => preview.replaceWith(controls)),
    );
    controls.replaceWith(preview);
  });
  container.append(controls);
}

function controlResult(container, path, route, approval, availability, reload) {
  container.append(
    element("p", `Отправка разрешена с ${localTime.format(new Date(approval.scheduled_at))} (${localTime.resolvedOptions().timeZone}).`),
    controlContent(approval.title, approval.text),
  );
  if (!route.current || approval.revoked_at) return;
  const approvalPath = `${path}/approvals/${encodeURIComponent(approval.id)}`;
  if (approval.can_start_new_test && availability.adapter_available) {
    container.append(button("Подготовить новый контрольный пост", async () => {
      const next = await api(`${approvalPath}/new-test`, "POST");
      const card = container.closest("details[id^='platform-']");
      history.replaceState(null, "", `#${card.id}/control-${next.id}`);
      location.reload();
    }));
  }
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
  const view = element("div", undefined, { className: "stack" });
  const message = element("p", undefined, { role: "status", hidden: true });
  host.replaceChildren(message, view);
  host.hidden = false;
  let timer, request = 0, previous;
  const active = () => view.isConnected && !host.hidden;
  const close = () => {
    clearTimeout(timer);
    host.replaceChildren();
    host.hidden = true;
  };
  function poll() {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (!active()) return;
      if (document.hidden || host.closest("details")?.open === false) poll();
      else void reload(true);
    }, 15000);
  }
  async function reload(background = false) {
    clearTimeout(timer);
    const current = ++request;
    let panel;
    try {
      panel = await api(`${path}/panel`);
    } catch (error) {
      if (!active() || current !== request) return;
      message.hidden = false;
      message.textContent = "Не удалось получить состояние. Панель повторит проверку автоматически.";
      poll();
      if (!background) showStatus(error.message);
      return;
    }
    if (!active() || current !== request) return;
    const { route, approval } = panel;
    const watching = route.current && approval && !approval.revoked_at && !route.qualified_at
      && !["published", "absent"].includes(approval.attempt_state)
      && ["queued", "running"].includes(approval.job_state)
      && !(panel.editor_confirms && approval.attempt_state === "accepted");
    if (watching) poll();
    let status = approval ? controlStatus(panel) : "";
    if (watching) status += " Статус обновляется автоматически.";
    if (message.textContent !== status) message.textContent = status;
    message.hidden = !status;
    const snapshot = JSON.stringify(panel);
    if (background && snapshot === previous) return;
    previous = snapshot;
    if (route.current) document.getElementById(`control-badge-${routeId}`)
      ?.replaceWith(controlBadge(routeId, Boolean(route.qualified_at)));
    const refresh = () => reload();
    view.replaceChildren(
      element("h3", `Контрольный пост · ${languageName(route.language)}`),
      externalLink(route.destination_url),
    );
    if (!route.current) view.append(element("p", "Откройте актуальный маршрут площадки."));
    else if (route.qualified_at) view.append(element("p", "Проверка пройдена. Можно выпускать посты в этот аккаунт."));
    else if (!panel.adapter_available) view.append(element("p", "Адаптер пока недоступен."));
    else if (!approval) controlPreview(view, path, route, refresh);
    if (approval) controlResult(view, path, route, approval, panel, refresh);
    view.append(button("Обновить маршрут", refresh), button("Закрыть маршрут", close));
  }
  await reload();
  host.focus();
}

export async function mountPlatforms() {
  const connected = localList({ title: "Подключённые площадки", empty: "Площадок пока нет." });
  const requests = localList({ title: "Заявки на адаптеры", empty: "Заявок на адаптеры нет." });
  records().replaceChildren(connected.root);
  const requestArea = document.querySelector("#adapter-requests");
  let cards = [];
  function reveal(id) {
    const index = cards.findIndex((card) => card.id === `platform-${id}`);
    if (index < 0) return;
    connected.reveal(index);
    cards[index].open = true;
    cards[index].querySelector("summary").focus();
  }
  async function refreshRequests() {
    try {
      const rows = await api("/channels/adapter-requests");
      requests.show(rows.map((request) => requestCard(request, reveal)));
      requestArea.replaceChildren(requests.root);
    } catch (error) {
      requestArea.textContent = error.message;
    }
  }
  const loadingRequests = refreshRequests();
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
  await Promise.all([listPlatforms(), loadingRequests]);

  async function listPlatforms() {
    const platforms = await api("/channels");
    let openRequestedControl;
    cards = platforms.map((platform) => {
      const card = element("details", undefined, { id: `platform-${platform.id}`, className: "card" });
      card.open = location.hash.split("/")[0] === `#${card.id}` || new URLSearchParams(location.search).get("platform") === platform.id;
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
      const destination = platform.destinations.find((item) => item.control_route_id
        && location.hash === `#${card.id}/control-${item.control_route_id}`);
      if (destination) openRequestedControl = () => openControlRoute(control, destination.control_route_id);
      card.append(
        summary, platformForm(platform, catalog, refresh, profile.languages,
          (route) => openControlRoute(control, route)),
        control,
      );
      return card;
    });
    connected.show(cards);
    connected.reveal(cards.findIndex((card) => card.open));
    if (openRequestedControl) await openRequestedControl();
  }
}

function requestCard(request, reveal) {
  const card = element("article", undefined, { className: "adapter-request stack" });
  const destinations = element("dl");
  for (const destination of request.destinations) {
    const address = element("dd");
    address.append(externalLink(destination.url));
    destinations.append(element("dt", languageName(destination.language)), address);
  }
  const heading = element("h3");
  const link = element("a", request.name, { href: `#platform-${request.platform_id}` });
  link.addEventListener("click", () => reveal(request.platform_id));
  heading.append(link);
  card.append(heading);
  if (request.destinations.length) card.append(destinations);
  else card.append(element("p", "Назначения выключены."));
  return card;
}

function showAdapters(catalog) {
  const adapters = localList({
    title: "Готовые адаптеры", empty: "Готовых адаптеров пока нет.",
    render: (rows) => {
      const list = element("ul");
      for (const adapter of rows) list.append(element("li", adapter.display_name ?? adapter.key));
      return [list];
    },
  });
  adapters.show(catalog);
  document.querySelector("#adapter-catalog").replaceChildren(adapters.root);
}
