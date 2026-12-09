import { api } from "./ui.js";

const query = new URLSearchParams(location.search);
const state = query.get("state");
const code = query.has("error") ? null : query.get("code");
history.replaceState(null, "", location.pathname);
const status = document.querySelector("#result");
try {
  if (!state) throw new Error("Откройте настройки площадки и начните подключение заново.");
  await api(document.body.dataset.finish, "POST", { state, code });
  status.textContent = code
    ? "Доступ подключён. Перед первой публикацией откройте площадку и нажмите «Проверить маршрут» у нужного канала."
    : "Подключение отменено.";
} catch (error) {
  status.textContent = error.message;
}
