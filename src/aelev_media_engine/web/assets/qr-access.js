import { api, button, element, label, languageName, showStatus } from "./ui.js";

async function qrCanvas(value) {
  const prefix = "data:image/png;base64,";
  if (typeof value !== "string" || !value.startsWith(prefix) || value.length > 1024 * 1024) {
    throw new Error("Не удалось показать QR-код. Запросите новый код.");
  }
  const bytes = Uint8Array.from(atob(value.slice(prefix.length)), (char) => char.charCodeAt(0));
  const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
  try {
    const canvas = element("canvas", undefined, {
      width: bitmap.width, height: bitmap.height, className: "pairing-qr",
    });
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", "QR-код для привязки телефона");
    canvas.getContext("2d").drawImage(bitmap, 0, 0);
    return canvas;
  } finally {
    bitmap.close();
  }
}

export function qrAccess(adapter, platform, language, configured, savedSettings, refresh) {
  const panel = element("details", undefined, { className: "access" });
  panel.dataset.qrAccess = "";
  panel.append(element("summary", configured ? "Обновить подключение номера" : "Подключить номер"));
  if (!platform) {
    panel.append(element("p", "Добавьте площадку, затем подключите номер по QR-коду."));
    return panel;
  }

  const settings = adapter.qr_authorization;
  const scope = { platform_id: platform.id, expected_version: platform.version, language };
  const targets = platform.destinations.filter((item) => !language || item.language === language);
  const status = element("p");
  status.setAttribute("role", "status");
  const content = element("div", undefined, { className: "stack" });
  let attempt;
  let timer;
  let generation = 0;
  let displayedQR;

  function reset() {
    generation += 1;
    clearTimeout(timer);
    content.replaceChildren();
    displayedQR = null;
    status.textContent = "";
    attempt = null;
    start.hidden = false;
  }

  function requireSaved() {
    if (!savedSettings()) throw new Error("Сначала сохраните настройки площадки.");
  }

  function selectChannels(channels) {
    if (!channels?.length) {
      status.textContent = "Номер подключён. Нет каналов с правом публикации. Проверьте права номера и повторите поиск.";
      content.replaceChildren(button("Повторить поиск каналов", () => check(generation)));
      return;
    }
    status.textContent = "Номер подключён. Выберите канал для каждого языка публикации.";
    const names = new Map();
    for (const channel of channels) names.set(channel.name, (names.get(channel.name) || 0) + 1);
    const inputs = targets.map((target) => {
      const select = element("select");
      const required = Boolean(language || target.enabled);
      select.append(new Option(required ? "Выберите канал" : "Пропустить язык", ""));
      for (const channel of channels) {
        const title = names.get(channel.name) > 1 ? `${channel.name} · ${channel.url}` : channel.name;
        select.append(new Option(title, channel.url));
      }
      if (channels.some((item) => item.url === target.url)) select.value = target.url;
      content.append(label(languageName(target.language), select));
      return { target, select, required };
    });
    content.append(button("Сохранить подключение", async () => {
      requireSaved();
      for (const { select, required, target } of inputs) {
        if (required && !select.value) throw new Error(`Выберите канал для языка «${languageName(target.language)}».`);
      }
      const destinations = inputs.filter(({ select }) => select.value).map(({ target, select }) =>
        ({ language: target.language, url: select.value }));
      if (!destinations.length) throw new Error("Выберите хотя бы один канал.");
      if (new Set(destinations.map((item) => item.url)).size !== destinations.length) {
        throw new Error("Для каждого языка выберите отдельный канал.");
      }
      await api(settings.finish_path, "POST", { ...scope, attempt, destinations });
      reset();
      await refresh();
      const card = document.getElementById(`platform-${platform.id}`);
      if (card) card.open = true;
      showStatus("Номер подключён. Выбранные каналы сохранены.");
    }));
  }

  async function render(result, active) {
    if (generation !== active || !panel.isConnected) return;
    clearTimeout(timer);
    attempt = result.attempt;
    if (result.status === "connected") {
      content.replaceChildren();
      displayedQR = null;
      selectChannels(result.channels);
      return;
    }
    if (result.status === "disconnected") {
      reset();
      status.textContent = "Соединение закрыто. Запросите новый QR-код.";
      return;
    }
    if (result.status === "qr") {
      status.textContent = "На телефоне откройте «Связанные устройства», нажмите «Привязка устройства» и отсканируйте код.";
      if (displayedQR !== result.qr) {
        const canvas = await qrCanvas(result.qr);
        if (generation !== active || !panel.isConnected) return;
        content.replaceChildren(canvas);
        displayedQR = result.qr;
      }
    } else {
      content.replaceChildren();
      displayedQR = null;
      status.textContent = "Готовим QR-код…";
    }
    timer = setTimeout(() => check(active), 3000);
  }

  async function check(active) {
    if (generation !== active || !panel.isConnected || !panel.open) return;
    if (!panel.closest(".card")?.open) {
      panel.open = false;
      reset();
      return;
    }
    try {
      await render(await api(settings.status_path, "POST", { ...scope, attempt }), active);
    } catch (error) {
      if (generation !== active) return;
      reset();
      status.textContent = error.message;
    }
  }

  const start = button("Показать QR-код", async () => {
    requireSaved();
    reset();
    start.hidden = true;
    status.textContent = "Подключаем номер…";
    const active = generation;
    try {
      const result = await api(settings.start_path, "POST", scope);
      if (generation !== active || !panel.isConnected) return;
      if (result.status === "starting") {
        attempt = result.attempt;
        await check(active);
      } else {
        await render(result, active);
      }
    } catch (error) {
      if (generation !== active) return;
      reset();
      status.textContent = error.message;
    }
  });
  panel.addEventListener("toggle", () => { if (!panel.open) reset(); });
  panel.append(start, status, content);
  if (document.body.dataset.telegramForm) {
    panel.append(element("p", "Если номер подключён на этом телефоне, откройте QR-код на компьютере и отсканируйте его телефоном."));
  }
  return panel;
}
