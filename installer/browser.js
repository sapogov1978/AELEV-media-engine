"use strict";

const savedInstallation = "media-engine-browser-setup-v1";
const form = document.querySelector("#hosting");
const starting = document.querySelector("#starting");
const working = document.querySelector("#working");
const frame = document.querySelector("#wizard");
const status = document.querySelector("#hosting-status");
const copy = document.querySelector("#copy-startup");
const parameters = document.querySelector("#startup-parameters");
const portal = form.elements.namedItem("portal");
const portalLink = document.querySelector("#hosting-portal");
let state = {};
let key;

try {
  state = JSON.parse(localStorage.getItem(savedInstallation) || "{}");
} catch {
  // Мастер может работать в открытой вкладке без хранения настроек браузером.
}

function save() {
  try {
    localStorage.setItem(savedInstallation, JSON.stringify(state));
  } catch {
    // Параметры сохраняются в памяти текущей вкладки.
  }
}

function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_");
}

function installationKey() {
  key ||= base64url(crypto.getRandomValues(new Uint8Array(32)));
  return key;
}

async function deriveAccess() {
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw", encoder.encode(installationKey()), {name: "HMAC", hash: "SHA-256"}, false, ["sign"],
  );
  const digest = await crypto.subtle.sign("HMAC", key, encoder.encode("aelev browser setup v1"));
  return base64url(new Uint8Array(digest)).replace(/=+$/, "");
}

function message(text, error = false) {
  status.hidden = !text;
  status.textContent = text;
  status.dataset.error = String(error);
}

function address(value, originOnly = true) {
  try {
    const url = new URL(value);
    if (url.protocol === "https:" && !url.username && !url.password
        && !/[\\\s]/.test(value) && !["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)
        && (!originOnly || (url.pathname === "/" && !url.search && !url.hash))) return url;
  } catch {
    // Форма покажет подсказку рядом с неполным адресом.
  }
  return null;
}

function updateHosting() {
  const selection = form.querySelector('input[name="hosting"]:checked');
  const details = document.getElementById("hosting-details");
  const label = selection.closest("label");
  if (label.nextElementSibling !== details) label.after(details);
  const render = selection.value === "render";
  form.querySelector("[data-render]").hidden = !render;
  form.querySelector("[data-own]").hidden = render;
  portal.disabled = render;
}

form.elements.hosting.value = state.hosting === "self_hosted" ? "self_hosted" : "render";
form.elements.origin.value = state.origin || "";
portal.value = state.portal || "";
portal.addEventListener("input", () => {
  const url = address(portal.value, false);
  portalLink.hidden = !url;
  if (url) portalLink.href = url.href;
  else portalLink.removeAttribute("href");
});
portal.dispatchEvent(new Event("input"));
for (const option of form.elements.hosting) option.addEventListener("change", updateHosting);
updateHosting();
if (state.access) copy.textContent = "Скопировать новые параметры запуска";

document.querySelector("#copy-image").addEventListener("click", async () => {
  const image = document.querySelector("#release-image");
  try {
    await navigator.clipboard.writeText(image.value);
    message("Адрес образа скопирован.");
  } catch {
    image.select();
    message("Скопируйте выделенный адрес образа.");
  }
});

copy.addEventListener("click", async () => {
  const lines = "AELEV_MEDIA_INSTALLATION_KEY=" + installationKey();
  try {
    await navigator.clipboard.writeText(lines);
    parameters.hidden = true;
    parameters.value = "";
    message("Параметры запуска скопированы.");
  } catch {
    parameters.value = lines;
    parameters.hidden = false;
    parameters.select();
    message("Скопируйте выделенную строку.");
  }
  state.access = await deriveAccess();
  save();
  copy.textContent = "Скопировать параметры запуска";
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const url = address(form.elements.origin.value);
  if (!url) {
    message("Укажите публичный HTTPS-адрес приложения без пути и параметров.", true);
    return;
  }
  if (!state.access) {
    message("Скопируйте параметры запуска и добавьте их в панели хостинга.", true);
    return;
  }
  state.hosting = form.elements.hosting.value;
  state.origin = url.origin;
  state.portal = portal.disabled ? "" : portal.value;
  save();
  event.submitter.disabled = true;
  message("Проверяем запуск приложения…");
  try {
    const access = state.access;
    const response = await fetch(url.origin + "/setup/browser", {
      method: "POST",
      headers: {"X-Setup-Code": access},
      credentials: "omit",
      redirect: "error",
      cache: "no-store",
      signal: AbortSignal.timeout(45000),
    });
    if (!response.ok) {
      const result = await response.json();
      throw new Error(result.detail || "Проверьте параметры запуска в панели хостинга.");
    }
    const {path} = await response.json();
    if (!["/setup", "/setup/finish"].includes(path)) throw new Error();
    const query = new URLSearchParams({hosting: state.hosting});
    if (state.portal) query.set("panel", state.portal);
    frame.src = url.origin + path + "?" + query + "#" + access;
    parameters.value = "";
    parameters.hidden = true;
    working.hidden = false;
    starting.hidden = true;
    message("");
  } catch (error) {
    message(error.name === "Error" && error.message
      ? error.message
      : "Сервис пока не открыл мастер. Проверьте адрес, параметры запуска и состояние выкладки.", true);
  } finally {
    event.submitter.disabled = false;
  }
});

document.querySelector("#hosting-back").addEventListener("click", () => {
  frame.removeAttribute("src");
  working.hidden = true;
  starting.hidden = false;
});

window.addEventListener("message", (event) => {
  if (event.source !== frame.contentWindow || event.origin !== state.origin) return;
  const expected = state.origin + "/manage/login";
  if (event.data?.type !== "media-setup-finished" || event.data.url !== expected) return;
  document.querySelector("#open-panel").href = expected;
  state = {};
  key = undefined;
  try { localStorage.removeItem(savedInstallation); } catch { /* Завершение доступно без хранилища. */ }
  frame.removeAttribute("src");
  working.hidden = true;
  document.querySelector("#done").hidden = false;
});
