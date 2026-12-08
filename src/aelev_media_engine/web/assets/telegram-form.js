import { startTelegramSession } from "./ui.js";

const area = document.querySelector("#telegram-section");
const initData = new URLSearchParams(location.hash.slice(1)).get("tgWebAppData");
history.replaceState(null, "", location.pathname + location.search);
try {
  if (!initData) throw new Error("Откройте форму из личного чата с ботом.");
  const response = await fetch(location.pathname, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ init_data: initData }), credentials: "omit", cache: "no-store",
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.detail || "Не удалось открыть форму.");
  startTelegramSession(result.token);
  document.body.dataset.permissions = result.permissions.join(" ");
  document.body.dataset.page = result.page;
  area.innerHTML = result.content;
  if (result.page === "users" && new URLSearchParams(location.search).has("add")) {
    document.querySelector("#add-actor").closest("details").open = true;
  }
  if (result.page === "settings") await import("./setup.js");
  else await import("./manage.js");
} catch (error) {
  area.textContent = error.message || "Откройте форму заново из чата.";
}
