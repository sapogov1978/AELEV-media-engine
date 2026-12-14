let telegramToken;
export function startTelegramSession(token) {
  telegramToken = token;
}
export function telegramHeaders() {
  return telegramToken ? { Authorization: `Bearer ${telegramToken}` } : {};
}
export function platformAccessAnchor() {
  return /^#platform-[0-9a-f-]{36}\/access-(?:shared|[0-9a-f-]{36})$/.test(location.hash) ? location.hash : "";
}
export function can(action) {
  return (document.body.dataset.permissions || "").split(" ").includes(action);
}

export function element(tag, text, properties = {}) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return Object.assign(node, properties);
}

export function button(text, click, className = "") {
  const node = element("button", text, { type: "button", className });
  node.addEventListener("click", () => action(node, click));
  return node;
}

export function submitButton(text) {
  return element("button", text, { type: "submit", className: "primary" });
}

export function label(text, control) {
  const node = element("label", undefined, { className: control.type === "checkbox" ? "check" : "" });
  if (control.type === "checkbox") node.append(control, text);
  else node.append(text, control);
  return node;
}

export function form(properties = {}) {
  return element("form", undefined, { method: "post", className: "stack", ...properties });
}

export function bindForm(node, callback) {
  node.addEventListener("submit", (event) => {
    event.preventDefault();
    void action(event.submitter, () => callback(node, event.submitter));
  });
}

function cookieValue(name) {
  const key = `${name}=`;
  return (document.cookie.split(";").map((entry) => entry.trim())
    .find((entry) => entry.startsWith(key)) || "").slice(key.length);
}

export async function api(path, method = "GET", body, extraHeaders = {}, { keepalive = false, withTotal = false } = {}) {
  const headers = { Accept: "application/json", ...extraHeaders, ...telegramHeaders() };
  if (method !== "GET" && document.body.dataset.csrfHeader) {
    headers[document.body.dataset.csrfHeader] = cookieValue(document.body.dataset.csrfCookie);
  }
  const options = { method, headers, credentials: telegramToken ? "omit" : "same-origin", cache: "no-store", keepalive };
  if (body instanceof FormData) {
    options.body = body;
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(`/api/v1${path}`, options);
  } catch {
    throw new Error("Не удалось связаться с сервером.");
  }
  if (response.status === 204) return undefined;
  const result = await response.json().catch(() => undefined);
  if (!response.ok) {
    if (response.status === 401 && document.body.dataset.page !== "login") {
      if (telegramToken) throw new Error("Сессия завершена. Откройте форму заново из чата.");
      window.location.assign((document.body.dataset.loginUrl || "/manage/login") + platformAccessAnchor());
    }
    const explanation = result?.detail;
    const error = new Error(typeof explanation === "string" ? explanation : "Не удалось выполнить запрос.");
    error.status = response.status;
    throw error;
  }
  if (withTotal) {
    const count = response.headers.get("X-Total-Count");
    if (!count || !Number.isSafeInteger(Number(count)) || Number(count) < 0) {
      throw new Error("Не удалось определить число страниц. Обновите список.");
    }
    return { result, total: Number(count) };
  }
  return result;
}

export function showStatus(text = "", error = false) {
  const status = document.querySelector("#status");
  status.textContent = text;
  status.dataset.error = String(error);
  status.hidden = !text;
}

export async function action(control, execute) {
  if (control) control.disabled = true;
  showStatus();
  try {
    await execute();
  } catch (error) {
    showStatus(error instanceof Error ? error.message : "Не удалось выполнить действие.", true);
  } finally {
    if (control) control.disabled = false;
  }
}

export function externalLink(address) {
  let url;
  try {
    url = new URL(address);
  } catch {
    return element("span", address);
  }
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) {
    return element("span", address);
  }
  return element("a", address, { href: url.href, target: "_blank", rel: "noopener noreferrer" });
}

export function records() {
  return document.querySelector("#records");
}

export function chip(text, active) {
  return element("span", text, { className: active ? "chip active" : "chip" });
}

const legacyLanguageNames = {
  ru: "Русский",
  "sr-Latn": "Сербский латиницей",
  en: "Английский",
};
const languageNames = new Intl.DisplayNames(["ru"], { type: "language", fallback: "none" });

export function languageName(tag, fallback = tag) {
  if (legacyLanguageNames[tag]) return legacyLanguageNames[tag];
  try {
    const name = languageNames.of(tag);
    return name ? name[0].toUpperCase() + name.slice(1) : fallback;
  } catch {
    return fallback;
  }
}

export function languageOptions() {
  const letters = "abcdefghijklmnopqrstuvwxyz";
  const tags = ["sr-Latn", "zh-Hans", "zh-Hant", "pt-BR", "en-US", "en-GB"];
  for (const first of letters) for (const second of letters) tags.push(first + second);
  const options = [];
  for (const tag of Intl.getCanonicalLocales(tags)) {
    const name = languageName(tag, null);
    if (name) options.push([tag, name]);
  }
  return options;
}
