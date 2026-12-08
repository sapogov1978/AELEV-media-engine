import { api, bindForm, button, element, externalLink, showStatus } from "./ui.js";

export async function mountProfile() {
  const form = document.querySelector("#profile-form");
  const telegram = document.querySelector("#profile-telegram");
  const names = { operator: "Оператор", editor: "Редактор", administrator: "Администратор" };

  async function refresh() {
    const profile = await api("/auth/profile");
    form.elements.login.value = profile.login;
    form.elements.email.value = profile.email || "";
    document.querySelector("#profile-roles").textContent =
      `Ваши роли · ${profile.roles.map((role) => names[role]).join(", ")}`;
    form.hidden = false;

    telegram.replaceChildren(element("h2", "Telegram"));
    if (profile.telegram_user_id !== null) {
      telegram.append(
        element("p", profile.telegram_username
          ? `Подключён · @${profile.telegram_username}`
          : `Подключён · ID ${profile.telegram_user_id}`),
        button("Отвязать Telegram", async () => {
          if (!window.confirm("Отвязать Telegram от вашей учётной записи?")) return;
          await api("/telegram/profile", "DELETE");
          if (document.body.dataset.telegramForm) {
            form.hidden = true;
            telegram.hidden = true;
            showStatus("Telegram отвязан. Закройте форму.");
            return;
          }
          await refresh();
          showStatus("Telegram отвязан.");
        }),
      );
    } else {
      telegram.append(element("p", "Telegram не подключён."));
      if (profile.roles.length) {
        telegram.append(button("Подключить Telegram", async () => {
          const invitation = await api("/telegram/profile/invitation", "POST");
          const link = externalLink(invitation.url);
          link.textContent = "Открыть бот";
          telegram.replaceChildren(
            element("h2", "Telegram"),
            element("p", "Откройте личный чат с ботом и нажмите Start. Ссылка действует 15 минут."),
            link,
            button("Проверить подключение", refresh),
          );
        }));
      }
    }
    telegram.hidden = false;
  }

  bindForm(form, async (node) => {
    const fields = new FormData(node);
    const newPassword = fields.get("new_password");
    await api("/auth/profile", "PATCH", {
      login: fields.get("login").trim(),
      email: fields.get("email").trim() || null,
      current_password: fields.get("current_password"),
      ...(newPassword ? { new_password: newPassword } : {}),
    });
    node.reset();
    if (newPassword) {
      if (document.body.dataset.telegramForm) {
        form.hidden = true;
        telegram.hidden = true;
        showStatus("Пароль сохранён. Закройте форму.");
      } else window.location.assign("/manage/login?section=profile");
      return;
    }
    await refresh();
    showStatus("Данные сохранены.");
  });
  await refresh();
}
