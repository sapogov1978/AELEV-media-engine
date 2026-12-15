import { setupAccess } from "./setup_access.js";
import { updatePanelLink } from "./setup_links.js";

const wizard = document.querySelector("#setup-form");
const embedded = Boolean(wizard && window.parent !== window);
const access = wizard ? await setupAccess("/setup/check/access") : null;
const form = wizard || document.querySelector("#installation-form");
const notice = document.querySelector("#status");
const sections = [...form.querySelectorAll("[data-step]")]
  .filter((section) => !embedded || section.dataset.step !== "deployment");
const publicAddressFields = [...form.querySelectorAll("[data-public-url]")];
const invalidPublicAddress = "Укажите публичный HTTPS-адрес приложения без пути и параметров.";
let step = 0;
let version;
let databaseChanged = false;
let storageChanged = false;
let workerChanged = false;
let modelChanged = false;
let mailWasEnabled = false;
const changedComponents = new Set();
const modelAddresses = {
  gemini: "https://generativelanguage.googleapis.com/v1beta/openai",
  ollama: "http://ollama:11434/v1",
  compatible: "https://provider.example/v1",
};
const modelStatus = form.querySelector("#model-list-status");
const botToken = "AELEV_MEDIA_EDITORIAL_BOT_TOKEN";
const storageFields = ["endpoint", "region", "bucket", "access_key", "secret_key"];
let modelOptions = new Map();
let modelLoad = 0;

const roles = ["editor", "writer", "reviewer"];
let effortOptions = new Map();

function defaultEffort(role, id) {
  if (id === "gpt-6-luna") return role === "writer" ? "none" : "low";
  if (id === "gpt-6.2-sol") return "xhigh";
  return "";
}

function showEfforts(role, selected = "") {
  const id = value(role + "_model");
  const levels = effortOptions.get(id) || [];
  const control = field(role + "_effort");
  const fallback = levels.length ? defaultEffort(role, id) : "";
  const label = fallback ? "По умолчанию (" + fallback + ")" : "Уровень выбирает поставщик";
  control.replaceChildren(new Option(label, ""));
  for (const level of levels) control.add(new Option(level, level));
  control.value = levels.includes(selected) ? selected : "";
  control.disabled = !levels.length;
}

function selectModels(options, selected = "", saved = null) {
  modelOptions = new Map(options.map(({ id, priced }) => [id, priced]));
  effortOptions = new Map(options.map(({ id, efforts }) => [id, efforts || []]));
  for (const name of ["model_name", ...roles.map(role => role + "_model")]) {
    const select = field(name);
    const current = name === "model_name" ? selected : saved?.[name] || select.value;
    select.replaceChildren(new Option("Выберите модель", ""));
    for (const id of modelOptions.keys()) select.add(new Option(id, id));
    if (modelOptions.has(current)) select.value = current;
    else if (name !== "model_name" && value("model_provider") === "openai" && modelOptions.has("gpt-6.2-sol")) {
      select.value = "gpt-6.2-sol";
    } else if (name !== "model_name") select.value = value("model_name");
  }
  for (const role of roles) {
    const key = role + "_effort";
    showEfforts(role, saved ? saved[key] : value(key));
  }
  updateVisibility();
}

function resetModels() {
  modelLoad += 1;
  selectModels([]);
  modelStatus.textContent = "Введите данные для подключения к поставщику.";
}

function field(name) {
  return form.elements.namedItem(name);
}

function value(name) {
  return field(name).value;
}

function text(name) {
  return value(name).trim() || null;
}

function secret(name) {
  return value(name) || null;
}

function status(message, error = false) {
  notice.hidden = !message;
  notice.textContent = message;
  notice.dataset.error = String(error);
}

function toggle(node, visible) {
  node.hidden = !visible;
  for (const input of node.querySelectorAll("input, select, button")) input.disabled = !visible;
}

function updateVisibility() {
  for (const details of form.querySelectorAll("[data-choice-fields]")) {
    const label = details.parentElement.querySelector('input[type="radio"]:checked').closest("label");
    if (label.nextElementSibling !== details) label.after(details);
  }
  const neon = value("database_kind") === "neon";
  for (const node of form.querySelectorAll("[data-database-provider]")) {
    toggle(node, node.dataset.databaseProvider === value("database_kind"));
  }
  for (const node of form.querySelectorAll("[data-database]")) {
    toggle(node, !neon && node.dataset.database === value("database_method"));
  }
  for (const node of form.querySelectorAll("[data-neon-method]")) {
    toggle(node, neon && node.dataset.neonMethod === value("neon_method"));
  }
  const mode = workerMode();
  const onRender = value("deployment") === "render";
  field("public_url").required = Boolean(wizard);
  for (const node of form.querySelectorAll("[data-worker]")) {
    toggle(node, node.dataset.worker === mode);
  }
  for (const node of form.querySelectorAll("[data-worker-provider]")) {
    toggle(node, node.dataset.workerProvider === value("worker"));
  }
  for (const hint of form.querySelectorAll("[data-address-provider]")) {
    const inActiveMode = !hint.closest("[data-worker][hidden]");
    toggle(hint, inActiveMode && hint.dataset.addressProvider === value("deployment"));
  }
  toggle(form.querySelector("[data-worker-interval]"), mode !== "external");
  form.querySelector("[data-worker-local-render]").hidden = mode !== "local" || !onRender;
  const provider = value("model_provider");
  field("model_name").required = provider !== "disabled";
  for (const node of form.querySelectorAll("[data-model-provider]")) {
    toggle(node, node.dataset.modelProvider === provider);
  }
  toggle(form.querySelector("[data-openai]"), provider !== "disabled");
  for (const role of roles) {
    const id = value(role + "_model");
    field(role + "_model").required = provider !== "disabled";
    field(role + "_effort").disabled = provider !== "openai" || !effortOptions.get(id)?.length;
  }
  form.querySelector("[data-reasoning-note]").hidden = !roles.some((role) =>
    ["high", "xhigh", "max"].includes(value(role + "_effort") || defaultEffort(role, value(role + "_model")))
  );
  toggle(form.querySelector("[data-model-endpoint]"), Boolean(modelAddresses[provider]));
  toggle(form.querySelector("[data-model-format]"), Boolean(modelAddresses[provider]));
  field("model_api_base").placeholder = modelAddresses[provider] || "";
  const storageProvider = value("storage_provider");
  for (const node of form.querySelectorAll("[data-storage-provider]")) {
    toggle(node, node.dataset.storageProvider === storageProvider);
  }
  if (wizard) {
    const botSetup = value("bot_setup");
    for (const node of form.querySelectorAll("[data-bot-setup]")) {
      toggle(node, node.dataset.botSetup === botSetup);
    }
  }
  form.querySelector("[data-render-help]").hidden = !onRender;
  if (!wizard) {
    const mail = form.querySelector('[data-component-group="mail"]');
    const enabled = mail.querySelector("[data-mail-enabled]").checked;
    toggle(mail.querySelector(".fields"), enabled);
    for (const name of ["AELEV_MEDIA_SMTP_HOST", "AELEV_MEDIA_EMAIL_FROM"]) {
      field(name).required = enabled;
    }
    form.querySelector("[data-tick-url]").textContent = value("public_url")
      ? value("public_url").replace(/\/$/, "") + "/internal/tick" : "/internal/tick";
    updatePanelLink(field("worker_settings_url"), form.querySelector("[data-open-scheduler]"));
  }
}

function database() {
  const kind = value("database_kind");
  if (kind === "neon") {
    if (value("neon_method") === "url") return { kind, url: secret("neon_url") };
    return {
      kind, database: text("neon_database"), username: text("neon_role"),
      neon: {
        api_key: secret("neon_key"), project_id: text("neon_project"),
        branch_id: text("neon_branch"),
      },
    };
  }
  switch (value("database_method")) {
    case "url":
      return { kind, url: secret("database_url") };
    default:
      return {
        kind, host: text("database_host"), port: Number(value("database_port")),
        database: text("database_name"), username: text("database_username"),
        password: secret("database_password"), tls: value("database_tls"),
      };
  }
}

function deployment() {
  return { kind: value("deployment"), public_url: text("public_url") };
}

function checkPublicAddress(httpsRequired) {
  const raw = text("public_url");
  if (!raw && !httpsRequired) return;
  let address;
  try {
    address = new URL(raw);
  } catch {
    throw new Error(invalidPublicAddress);
  }
  const localhost = ["localhost", "127.0.0.1", "[::1]"].includes(address.hostname);
  const usableProtocol = address.protocol === "https:"
    || (!httpsRequired && localhost && address.protocol === "http:");
  if (!usableProtocol || (httpsRequired && localhost)
      || address.username || address.password || address.pathname !== "/"
      || /[?#\\\s]/.test(raw)) {
    throw new Error(invalidPublicAddress);
  }
  syncPublicAddress(address.origin);
}

function storageSelection() {
  const provider = value("storage_provider");
  return {
    storage_provider: provider,
    storage: {
      endpoint: text("storage_endpoint"), region: text("storage_region"),
      bucket: text("storage_bucket"), access_key: secret("storage_access_key"),
      secret_key: secret("storage_secret_key"),
    },
  };
}

function workerMode() {
  return ["cloudflare", "existing"].includes(value("worker")) ? "external" : value("worker");
}

function worker() {
  const mode = workerMode();
  return {
    mode, interval: Number(value("worker_interval")),
    provider: { cloudflare: "cloudflare", external: "scheduler" }[value("worker")] || null,
    tick_secret: !wizard && mode === "external" ? secret("tick_secret") : null,
    settings_url: value("worker") === "external" ? text("worker_settings_url") : null,
  };
}

function modelConnection() {
  return {
    provider: value("model_provider"),
    api_key: secret("model_key"),
    api_base: text("model_api_base"),
  };
}

function model() {
  if (value("model_provider") === "disabled") return { provider: "disabled" };
  return {
    ...modelConnection(), model: value("model_name"), search_url: text("model_search_url"),
    development: {
      reviewer_model: value("reviewer_model"), reviewer_effort: text("reviewer_effort"),
      editor_model: value("editor_model"), writer_model: value("writer_model"),
      editor_effort: text("editor_effort"), writer_effort: text("writer_effort"),
    },
    chat_format: text("model_chat_format"),
    monthly_budget_usd: text("model_budget") || "0",
  };
}

function components({ includeBot = true } = {}) {
  const result = {};
  const disableMail = !wizard && mailWasEnabled && !form.querySelector("[data-mail-enabled]").checked;
  for (const input of form.querySelectorAll("[data-component]")) {
    if (!wizard && input.closest('[data-component-group="mail"]') && !form.querySelector("[data-mail-enabled]").checked) {
      if (disableMail) result[input.name] = null;
      continue;
    }
    if (!wizard && !changedComponents.has(input.name)) continue;
    if (wizard && input.name === botToken && !includeBot) continue;
    if (input.dataset.component === "checkbox") result[input.name] = String(input.checked);
    else if (input.dataset.component === "topics") {
      result[input.name] = JSON.stringify(input.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean));
    } else if (input.dataset.component === "password") {
      if (input.value) result[input.name] = input.value;
    } else result[input.name] = input.value.trim() || null;
  }
  for (const input of form.querySelectorAll("[data-clear-component]:checked")) {
    result[input.dataset.clearComponent] = null;
  }
  return result;
}

async function request(path, method, body) {
  const headers = { Accept: "application/json" };
  const telegram = Boolean(document.body.dataset.telegramForm);
  if (telegram) Object.assign(headers, (await import("./ui.js")).telegramHeaders());
  if (wizard) headers["X-Setup-Code"] = access;
  if (method !== "GET" && !wizard && !telegram) {
    const key = document.body.dataset.csrfCookie + "=";
    const cookie = document.cookie.split("; ").find((entry) => entry.startsWith(key));
    headers[document.body.dataset.csrfHeader] = cookie?.slice(key.length) || "";
  }
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method, headers, credentials: telegram ? "omit" : "same-origin", cache: "no-store",
    body: body ? JSON.stringify(body) : undefined,
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (telegram && response.status === 401) throw new Error("Откройте форму заново из чата.");
    if (!wizard && response.status === 401) window.location.assign("/manage/login?section=settings");
    throw new Error(typeof result.detail === "string" ? result.detail : "Проверьте заполненные поля.");
  }
  return result;
}

async function loadModels() {
  const load = ++modelLoad;
  modelStatus.textContent = "Загружаем модели…";
  try {
    const result = await request(
      wizard ? "/setup/models" : "/api/v1/settings/installation/models", "POST", modelConnection(),
    );
    if (load !== modelLoad) return;
    const selected = value("model_name");
    selectModels(result.models, selected);
    modelStatus.textContent = result.models.length
      ? "Выберите модель из списка."
      : "Поставщик не вернул подходящих моделей.";
  } catch (error) {
    if (load === modelLoad) modelStatus.textContent = error.message;
  }
}

function loadAvailableModels() {
  if (wizard && !access) return;
  const { provider, api_key, api_base } = modelConnection();
  if (provider === "ollama" || (provider === "compatible" ? api_base : api_key)) {
    void loadModels();
  }
}

form.querySelector("[data-load-models]").addEventListener("click", () => void loadModels());

for (const name of ["model_key", "model_api_base"]) {
  field(name).addEventListener("input", () => {
    resetModels();
  });
  field(name).addEventListener("change", loadAvailableModels);
}

form.addEventListener("change", (event) => {
  if (event.target.closest('[data-step="database"]')) databaseChanged = true;
  if (event.target.closest('[data-step="storage"]')) storageChanged = true;
  if (event.target.closest('[data-step="worker"]')) workerChanged = true;
  if (event.target.closest('[data-step="model"]')) modelChanged = true;
  if (event.target.dataset.component) changedComponents.add(event.target.name);
  if (event.target.name === "storage_provider") {
    for (const name of storageFields) {
      field("storage_" + name).value = "";
      if (name.endsWith("key")) field("storage_" + name).placeholder = "";
    }
  }
  if (event.target.name === "model_provider") {
    field("model_api_base").value = "";
    field("model_chat_format").value = "";
    field("model_key").value = "";
    field("model_key").placeholder = "";
    resetModels();
    if (value("model_provider") === "ollama") loadAvailableModels();
  }
  for (const role of roles) {
    const name = role + "_model";
    if (event.target.name === "model_name" && !value(name)) {
      field(name).value = value("model_name");
      showEfforts(role);
    } else if (event.target.name === name) showEfforts(role);
  }
  if (event.target.name === "model_name") {
    modelStatus.textContent = modelOptions.get(value("model_name")) === false
      ? "Поставщик не указал тариф. Расходы на эту модель будут без оценки."
      : "";
  }
  updateVisibility();
});
function syncPublicAddress(address) {
  for (const input of publicAddressFields) {
    if (input.value !== address) input.value = address;
  }
}

for (const input of publicAddressFields) {
  const update = () => {
    syncPublicAddress(input.value);
    if (notice.textContent === invalidPublicAddress) status("");
  };
  input.addEventListener("input", update);
  input.addEventListener("change", update);
}

if (wizard) {
  form.addEventListener("invalid", (event) => {
    const group = event.target.closest("details");
    if (group) group.open = true;
  }, true);
  for (const panel of form.querySelectorAll("[data-provider-panel]")) {
    const input = panel.querySelector("input");
    input.addEventListener("input", () => {
      updatePanelLink(input, panel.querySelector("a"));
      if (input.name === "deployment_panel" || /_public_url_panel$/.test(input.name)) {
        for (const peer of form.querySelectorAll('[name="deployment_panel"], [name$="_public_url_panel"]')) {
          if (peer !== input) {
            peer.value = input.value;
            updatePanelLink(peer, peer.closest("[data-provider-panel]").querySelector("a"));
          }
        }
      }
    });
  }
  field("worker_settings_url").addEventListener("input", (event) => {
    updatePanelLink(event.target, form.querySelector("[data-open-scheduler]"));
  });
}
form.querySelector("[data-generate-secret]")?.addEventListener("click", () => {
  const input = field("tick_secret");
  workerChanged = true;
  input.type = "text";
  input.value = Array.from(crypto.getRandomValues(new Uint8Array(24)),
    (digit) => digit.toString(16).padStart(2, "0")).join("");
  input.select();
});

function showStep() {
  sections.forEach((section, index) => {
    section.hidden = index !== step;
    section.disabled = index !== step;
  });
  const offset = embedded ? 1 : 0;
  document.querySelector("#setup-progress").textContent =
    `Шаг ${step + 1 + offset} из ${sections.length + offset}`;
  form.querySelector("[data-back]").hidden = step === 0;
  form.querySelector("[data-skip-mail]").hidden = sections[step].dataset.step !== "components";
  updateVisibility();
}

function fillSettings(settings) {
  modelLoad += 1;
  version = settings.version;
  const db = settings.database;
  form.querySelector('[data-page-help="database"]').textContent =
    `Текущее подключение: ${db.host || "localhost"}:${db.port} / ${db.database}.`;
  field("database_kind").value = db.kind;
  field("database_host").value = db.host || "";
  field("database_port").value = db.port;
  field("database_name").value = db.database || "";
  field("database_username").value = db.username || "";
  field("database_tls").value = db.tls === "verify-ca" ? "require" : db.tls;
  field("database_password").placeholder = "Сохранён. Введите новый пароль для изменения.";
  field("deployment").value = settings.deployment.kind;
  field("public_url").value = settings.deployment.public_url || "";
  const unknownScheduler = settings.worker.mode === "external" && !settings.worker.provider;
  form.querySelector("[data-existing-scheduler]").hidden = !unknownScheduler;
  field("worker").value = unknownScheduler ? "existing"
    : settings.worker.provider === "cloudflare" ? "cloudflare" : settings.worker.mode;
  field("worker_interval").value = settings.worker.interval;
  field("worker_settings_url").value = settings.worker.settings_url || "";
  field("tick_secret").placeholder = settings.worker.secret_saved ? "Сохранён" : "";
  for (const [control, property] of [
    ["model_provider", "provider"],
    ["model_api_base", "api_base"], ["model_search_url", "search_url"],
    ["model_chat_format", "chat_format"],
    ["model_budget", "monthly_budget_usd"],
  ]) field(control).value = settings.model[property] ?? "";
  if (Number(value("model_budget")) === 0) field("model_budget").value = "";
  const selected = settings.model.model;
  const savedRoles = settings.model.development;
  const ids = new Set([selected, savedRoles?.editor_model, savedRoles?.writer_model, savedRoles?.reviewer_model].filter(Boolean));
  const known = Array.from(ids, (id) => ({id, priced: true, efforts: settings.model.efforts?.[id]}));
  selectModels(settings.model.provider === "disabled" ? [] : known, selected, savedRoles);
  modelStatus.textContent = "Чтобы сменить модель, загрузите список.";
  field("model_key").placeholder = settings.model.key_saved ? "Сохранён в настройках" : "";
  field("storage_provider").value = settings.storage_provider || "neon";
  for (const name of ["endpoint", "region", "bucket"]) {
    field("storage_" + name).value = settings.storage?.[name] || "";
  }
  for (const name of ["storage_access_key", "storage_secret_key"]) {
    field(name).value = "";
    field(name).placeholder = settings.storage ? "Сохранён. Введите ключ при замене подключения." : "";
  }
  for (const name of ["database_password", "database_url", "neon_url", "neon_key", "tick_secret", "model_key"]) {
    field(name).value = "";
  }
  databaseChanged = false;
  storageChanged = false;
  modelChanged = false;
  workerChanged = false;
  field("tick_secret").type = "password";
  for (const input of form.querySelectorAll("[data-component]")) {
    const entry = settings.components?.[input.name];
    if (input.dataset.component === "password") {
      input.value = "";
      input.placeholder = entry?.saved ? "Сохранён" : "";
    } else if (input.dataset.component === "checkbox") input.checked = entry?.value === "true";
    else if (input.dataset.component === "topics") {
      try { input.value = JSON.parse(entry?.value || "[]").join("\n"); }
      catch { input.value = ""; }
    } else input.value = entry?.value || "";
  }
  for (const input of form.querySelectorAll("[data-clear-component]")) {
    input.checked = false;
    input.closest("[data-clear-label]").hidden = !settings.components?.[input.dataset.clearComponent]?.saved;
  }
  mailWasEnabled = Boolean(settings.components?.AELEV_MEDIA_SMTP_HOST?.value);
  form.querySelector("[data-mail-enabled]").checked = mailWasEnabled;
  changedComponents.clear();
  form.hidden = false;
  updateVisibility();
  if (!settings.editable) {
    for (const section of sections) section.disabled = true;
    form.querySelector('[type="submit"]').hidden = true;
    status("Чтобы сохранять изменения, задайте на сервере постоянный ключ AELEV_MEDIA_INSTALLATION_KEY и перезапустите приложение.");
  }
}

let busy = false;
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy) return;
  busy = true;
  const submit = event.submitter;
  const activeSection = wizard ? sections[step] : null;
  if (submit) submit.disabled = true;
  if (activeSection) activeSection.disabled = true;
  status("");
  try {
    if (!wizard) {
      const saved = await request("/api/v1/settings/installation", "PUT", {
        version, database: databaseChanged ? database() : null, deployment: deployment(),
        ...(workerChanged ? {worker: worker()} : {}),
        ...(modelChanged ? {model: model()} : {}),
        ...(storageChanged ? storageSelection() : {}),
        components: components(),
      });
      fillSettings(saved);
      status("Настройки сохранены.");
      return;
    }
    const section = sections[step].dataset.step;
    status("Проверяем настройки…");
    if (section === "database") await request("/setup/check/database", "POST", database());
    if (section === "deployment") {
      checkPublicAddress(true);
      await request("/setup/check/deployment", "POST", deployment());
    }
    if (section === "worker") {
      checkPublicAddress(true);
      await request("/setup/check/worker", "POST", { worker: worker(), deployment: deployment() });
    }
    if (section === "model") await request("/setup/check/model", "POST", model());
    if (section === "storage") {
      const { storage } = storageSelection();
      await request("/setup/check/storage", "POST", storage);
    }
    if (section === "telegram") {
      checkPublicAddress(true);
      await request("/setup/check/bot", "POST", { token: secret(botToken), deployment: deployment() });
    }
    if (section === "components") {
      if (submit?.hasAttribute("data-skip-mail")) {
        for (const input of form.querySelectorAll('[data-component-group="mail"] [data-component]')) {
          input.value = "";
        }
      } else {
        await request("/setup/check/components", "POST", {
          deployment: deployment(), components: components({ includeBot: false }),
        });
      }
    }
    if (section === "owner") {
      status("Проверяем параметры и готовим базу…");
      await request("/setup/complete", "POST", {
        database: database(), deployment: deployment(), worker: worker(), model: model(),
        ...storageSelection(), components: components(),
        login: text("login"), password: secret("password"),
      });
      form.reset();
      window.location.replace("/setup/finish" + window.location.search + (embedded ? "#" + access : ""));
      return;
    }
    step += 1;
    showStep();
    status("");
  } catch (error) {
    status(error.message, true);
  } finally {
    busy = false;
    if (submit) submit.disabled = false;
    if (activeSection && !activeSection.hidden) activeSection.disabled = false;
  }
});

if (wizard && access) {
  if (embedded) {
    const deploymentSection = form.querySelector('[data-step="deployment"]');
    deploymentSection.hidden = true;
    deploymentSection.disabled = true;
    field("deployment").value = new URLSearchParams(location.search).get("hosting") === "self_hosted"
      ? "self_hosted" : "render";
    syncPublicAddress(location.origin);
    for (const input of publicAddressFields) input.readOnly = true;
  }
  form.querySelector("[data-back]").addEventListener("click", () => {
    if (busy || step === 0) return;
    step -= 1;
    status("");
    showStep();
  });
  showStep();
  form.hidden = false;
} else if (!wizard) {
  request("/api/v1/settings/installation", "GET").then(fillSettings)
    .catch((error) => status(error.message, true));
}
