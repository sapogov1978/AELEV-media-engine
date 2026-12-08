import { clearSetupAccess, setupAccess } from "./setup_access.js";
import { updatePanelLink } from "./setup_links.js";

async function copyText(content) {
  try {
    if (navigator.clipboard?.write && typeof ClipboardItem === "function") {
      await navigator.clipboard.write([new ClipboardItem({ "text/plain": content })]);
    } else {
      await navigator.clipboard.writeText(await content);
    }
    return true;
  } catch {
    return false;
  }
}

async function start(page) {
  const access = await setupAccess("/setup/finish/access");
  if (!access) return;
  page.hidden = false;
  const status = document.querySelector("#finish-status");
  const finish = document.querySelector("#finish-installation");
  const telegram = document.querySelector("#finish-telegram");
  const attach = document.querySelector("#attach-telegram");
  const link = document.querySelector("#telegram-invitation");
  const telegramStatus = document.querySelector("#telegram-status");
  const hostingPanel = document.querySelector("#worker-hosting-panel");
  if (hostingPanel) {
    const value = new URLSearchParams(location.search).get("panel");
    try {
      const url = new URL(value);
      if (url.protocol === "https:" && !url.username && !url.password) {
        hostingPanel.href = url.href;
        hostingPanel.hidden = false;
      }
    } catch {
      // Ссылка отображается, если пользователь указал панель хостинга.
    }
  }

  function message(node, value, error = false) {
    node.hidden = false;
    node.textContent = value;
    node.dataset.error = String(error);
  }

  async function request(operation) {
    const reply = await fetch("/setup/finish/" + operation, {
      method: "POST",
      headers: { Accept: "application/json", "X-Setup-Code": access },
      cache: "no-store",
    });
    const result = await reply.json();
    if (!reply.ok) throw new Error(result.detail || "Проверка пока недоступна.");
    return result;
  }

  async function invite() {
    attach.disabled = true;
    try {
      const { invitation } = await request("bot");
      if (invitation) {
        link.href = invitation;
        link.hidden = false;
        attach.hidden = false;
        message(telegramStatus, "Откройте бота и нажмите «Начать». Затем нажмите «Далее» здесь.");
      } else {
        message(telegramStatus, "Аккаунт Telegram уже привязан.");
      }
    } finally {
      attach.disabled = false;
    }
  }

  const schedulerSettings = document.querySelector("#scheduler-settings-url");
  schedulerSettings?.addEventListener("input", () => {
    updatePanelLink(schedulerSettings, document.querySelector("#scheduler-settings-link"));
  });

  const renderCopy = page.querySelector("[data-copy-render]");
  if (renderCopy) {
    const input = page.querySelector('[data-values="render"]');
    const copyStatus = document.querySelector("#render-copy-status");
    renderCopy.addEventListener("click", async () => {
      renderCopy.disabled = true;
      input.value = "";
      input.hidden = true;
      copyStatus.hidden = true;
      try {
        const lines = request("parameters").then(({ render }) =>
          Object.entries(render).map(([name, value]) => name + "=" + value).join("\n"),
        );
        const [text, copied] = await Promise.all([lines, copyText(lines)]);
        if (copied) {
          message(copyStatus, "Подключение скопировано.");
        } else {
          input.value = text;
          input.hidden = false;
          input.focus();
          input.select();
          message(copyStatus, "Скопируйте выделенный текст.");
        }
      } catch (error) {
        message(copyStatus, error.message, true);
      } finally {
        renderCopy.disabled = false;
      }
    });
  }

  const workerCopy = page.querySelector("[data-copy-worker-code]");
  if (workerCopy) {
    const input = page.querySelector('[data-values="worker-code"]');
    const copyStatus = document.querySelector("#worker-code-status");
    workerCopy.addEventListener("click", async () => {
      workerCopy.disabled = true;
      input.hidden = true;
      try {
        const script = fetch("/setup/finish/assets/worker.mjs").then((response) => {
          if (!response.ok) throw new Error("Не удалось загрузить скрипт Worker.");
          return response.text();
        });
        const [text, copied] = await Promise.all([script, copyText(script)]);
        if (copied) message(copyStatus, "Скрипт скопирован.");
        else {
          input.value = text;
          input.hidden = false;
          input.focus();
          input.select();
          message(copyStatus, "Скопируйте выделенный скрипт.");
        }
      } catch (error) {
        message(copyStatus, error.message, true);
      } finally {
        workerCopy.disabled = false;
      }
    });
  }

  const workerParameters = page.querySelector('[data-parameters="worker"]');
  if (workerParameters) {
    const target = page.querySelector('[data-values="worker"]');
    workerParameters.addEventListener("click", async () => {
      const fields = target.querySelectorAll("[data-parameter-name]");
      if (!target.hidden) {
        for (const input of fields) input.value = "";
        target.hidden = true;
        workerParameters.textContent = "Показать адрес и ключ";
        return;
      }
      try {
        const { worker } = await request("parameters");
        for (const input of fields) input.value = worker[input.dataset.parameterName];
        target.hidden = false;
        workerParameters.textContent = "Скрыть адрес и ключ";
        target.querySelector('input[data-parameter-name="AELEV_MEDIA_TICK_SECRET"]').type = "password";
        document.querySelector("#worker-copy-status").hidden = true;
      } catch (error) {
        message(status, error.message, true);
      }
    });
  }

  for (const button of page.querySelectorAll("[data-copy-parameter]")) {
    button.addEventListener("click", async () => {
      const field = page.querySelector('[data-parameter-name="' + button.dataset.copyParameter + '"]');
      const copyStatus = document.querySelector("#worker-copy-status");
      try {
        await navigator.clipboard.writeText(field.value);
        message(copyStatus, "Скопировано.");
      } catch {
        field.type = "text";
        field.select();
        message(copyStatus, "Скопируйте выделенное значение.");
      }
    });
  }

  if (telegram) {
    attach.addEventListener("click", async () => {
      try {
        await invite();
      } catch (error) {
        message(telegramStatus, error.message, true);
      }
    });
  }

  finish.addEventListener("click", async () => {
    finish.disabled = true;
    try {
      message(status, "Проверяем запуск приложения…");
      const { app_ready, worker_ready, bot_ready } = await request("status");
      if (!app_ready) return;
      if (telegram && !bot_ready) {
        telegram.hidden = false;
        if (link.hidden) await invite();
      }
      if (!worker_ready || !bot_ready) {
        const waiting = [];
        if (!worker_ready) waiting.push("Ждём, когда обработчик выполнит проверочную задачу.");
        if (!bot_ready) waiting.push("Ждём привязки Telegram.");
        message(status, waiting.join(" "));
        return;
      }
      const result = await request("complete");
      clearSetupAccess();
      for (const field of page.querySelectorAll("input, textarea")) field.value = "";
      if (window.parent !== window) {
        window.parent.postMessage({type: "media-setup-finished", url: result.url}, "*");
      } else {
        window.location.replace(result.url);
      }
    } catch (error) {
      message(status, error.message, true);
    } finally {
      finish.disabled = false;
    }
  });
}

const page = document.querySelector("#setup-finish");
if (page) void start(page);
else clearSetupAccess();
