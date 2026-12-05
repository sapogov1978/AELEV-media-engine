import {
  api, bindForm, button, chip, element, externalLink, form, label, languages, records, showStatus,
  submitButton,
} from "./ui.js";

function accessInputs(title, schema) {
  const panel = element("details", undefined, { className: "access" });
  panel.append(element("summary", title));
  const fields = new Map();
  for (const field of schema) {
    const input = element("input", undefined, {
      type: field.secret ? "password" : "text", autocomplete: "off",
    });
    fields.set(field.name, { input, label: field.label, required: field.required });
    panel.append(label(field.required ? `${field.label} (обязательно)` : field.label, input));
  }
  return { panel, fields };
}

function accessValues(fields) {
  const entered = [...fields.entries()].filter(([, field]) => field.input.value !== "");
  if (!entered.length) return undefined;
  for (const field of fields.values()) {
    if (field.required && !field.input.value) throw new Error(`Заполните поле «${field.label}».`);
  }
  return Object.fromEntries(entered.map(([name, field]) => [name, field.input.value]));
}

function destinationFields(language, destination) {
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
    element("legend", languages[language]),
    label("Адрес аккаунта", url),
    label("Назначение включено", enabled),
  );
  if (destination) {
    const status = element("div", undefined, { className: "actions" });
    status.append(chip(destination.credentials_configured ? "Доступ настроен" : "Доступ не задан",
      destination.credentials_configured));
    if (destination.control_route_id) {
      status.append(button("Проверить маршрут", async () => {
        const route = await api(`/channels/control-routes/${encodeURIComponent(destination.control_route_id)}`);
        if (!route.current) showStatus("Сохраните актуальные настройки маршрута.", true);
        else showStatus(route.qualified_at ? "Маршрут прошёл проверку." : "Маршрут ждёт проверки.");
      }));
    }
    group.append(status);
  }
  const access = element("div");
  group.append(access);
  return { group, url, enabled, access, language, fields: new Map() };
}

function platformForm(platform, adapters, refresh) {
  const node = form();
  const common = element("div");
  let commonFields = new Map();
  const name = element("input", undefined, {
    value: platform?.name ?? "", maxLength: 300, required: true,
  });
  const enabled = element("input", undefined, {
    type: "checkbox", checked: platform?.enabled ?? true,
  });
  const select = element("select");
  select.append(new Option("Без адаптера", ""));
  for (const adapter of adapters) select.append(new Option(adapter.key, adapter.key));
  if (platform?.adapter && !adapters.some((adapter) => adapter.key === platform.adapter)) {
    select.append(new Option(`${platform.adapter} (нет в реестре)`, platform.adapter));
  }
  select.value = platform?.adapter ?? "";
  const accounts = Object.keys(languages).map((language) => destinationFields(
    language, platform?.destinations.find((item) => item.language === language),
  ));

  function initializeAccess() {
    const schema = adapters.find((adapter) => adapter.key === select.value)?.fields ?? [];
    common.replaceChildren();
    commonFields = new Map();
    for (const account of accounts) {
      account.access.replaceChildren();
      account.fields = new Map();
    }
    if (!schema.length) return;
    const shared = accessInputs("Общие данные доступа", schema);
    commonFields = shared.fields;
    common.append(shared.panel);
    for (const account of accounts) {
      const access = accessInputs("Данные доступа для этого назначения", schema);
      account.fields = access.fields;
      account.access.append(access.panel);
    }
  }

  select.addEventListener("change", initializeAccess);
  initializeAccess();
  const metadata = element("div", undefined, { className: "fields" });
  metadata.append(label("Название площадки", name), label("Адаптер", select));
  const destinations = element("div", undefined, { className: "destinations" });
  destinations.append(...accounts.map((account) => account.group));
  const actions = element("div", undefined, { className: "actions" });
  actions.append(submitButton(platform ? "Сохранить площадку" : "Добавить"));
  node.append(metadata, label("Площадка включена", enabled), common, destinations, actions);
  bindForm(node, async () => {
    const payload = {
      name: name.value.trim(),
      enabled: enabled.checked,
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

export async function mountPlatforms() {
  const add = document.querySelector("#add-platform");
  const catalog = await api("/channels/adapters");
  add.append(platformForm(null, catalog, refresh));
  await refresh();

  async function refresh() {
    const platforms = await api("/channels");
    records().replaceChildren(...platforms.map((platform) => {
      const card = element("details", undefined, { className: "card" });
      const summary = element("summary");
      summary.append(
        element("span", platform.name),
        chip(platform.enabled ? "Включена" : "Выключена", platform.enabled),
        chip(platform.adapter || "Нужен адаптер", Boolean(platform.adapter)),
      );
      card.append(summary, platformForm(platform, catalog, refresh));
      return card;
    }));
    if (!platforms.length) {
      records().append(element("p", "Площадок пока нет.", { className: "empty" }));
    }
  }
}

export async function mountRequests() {
  const requests = await api("/channels/adapter-requests");
  records().replaceChildren(...requests.map((request) => {
    const card = element("article", undefined, { className: "card stack" });
    const destinations = element("dl");
    for (const destination of request.destinations) {
      const address = element("dd");
      address.append(externalLink(destination.url));
      destinations.append(element("dt", languages[destination.language]), address);
    }
    card.append(element("h2", request.name));
    if (request.destinations.length) card.append(destinations);
    else card.append(element("p", "Назначения выключены."));
    return card;
  }));
  if (!requests.length) {
    records().append(element("p", "Заявок на адаптеры нет.", { className: "empty" }));
  }
}
