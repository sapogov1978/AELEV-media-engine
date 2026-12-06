import {
  action, api, bindForm, button, chip, element, externalLink, form, label, records, showStatus, submitButton,
} from "./ui.js";

const roleLabels = {
  author: "Автор",
  editor: "Редактор",
  administrator: "Администратор",
};

function selectedRoles(fields) {
  const roles = fields.getAll("role");
  if (!roles.length) throw new Error("Выберите хотя бы одну роль.");
  return roles;
}

function roleInputs(current) {
  const group = element("fieldset", undefined, { className: "roles" });
  group.append(element("legend", "Роли"));
  for (const [role, title] of Object.entries(roleLabels)) {
    group.append(label(title, element("input", undefined, {
      name: "role", type: "checkbox", value: role, checked: current.includes(role),
    })));
  }
  return group;
}

function clearInvitation() {
  const panel = document.querySelector("#invitation");
  panel.hidden = true;
  panel.replaceChildren();
}

function invitationPath(actor) {
  return `/telegram/accounts/${encodeURIComponent(actor.actor_id)}/invitation`;
}

function showInvitation(actor, invitation) {
  const panel = document.querySelector("#invitation");
  const address = new URL(invitation.url);
  if (address.protocol !== "https:" || address.hostname !== "t.me") {
    throw new Error("Не удалось получить ссылку Telegram.");
  }
  const link = externalLink(address.href);
  link.textContent = "Открыть ссылку приглашения";
  panel.replaceChildren(
    element("h2", `Приглашение для ${actor.login}`),
    element("p", "Передайте ссылку пользователю лично."),
    link,
    element("p", `Действует до ${new Date(invitation.expires_at).toLocaleString("ru")}`),
    button("Скопировать ссылку", async () => {
      await navigator.clipboard.writeText(address.href);
      showStatus("Ссылка скопирована.");
    }),
    button("Скрыть ссылку", clearInvitation),
  );
  panel.hidden = false;
  panel.scrollIntoView({ block: "nearest" });
}

function showEmailResult(accepted) {
  showStatus(accepted
    ? "Почтовый сервис принял приглашение."
    : "Почтовый сервис не подтвердил отправку. Повторите отправку из карточки пользователя.",
  !accepted);
}

function showTelegramResult(accepted) {
  showStatus(accepted
    ? "Telegram принял уведомление о доступе."
    : "Telegram не подтвердил отправку. Уведомление можно отправить из карточки пользователя.",
  !accepted);
}

function actorCard(actor) {
  const path = `/auth/actors/${encodeURIComponent(actor.actor_id)}`;
  const card = element("details", undefined, { className: "card" });
  const summary = element("summary");
  summary.append(
    element("span", actor.login),
    chip(actor.enabled ? "Включён" : "Выключен", actor.enabled),
    chip(actor.telegram_user_id === null ? "Telegram не подключён" : "Telegram подключён",
      actor.telegram_user_id !== null),
  );
  const editor = form();
  const enabled = element("input", undefined, {
    name: "enabled", type: "checkbox", checked: actor.enabled,
  });
  const password = element("input", undefined, {
    name: "password", type: "password", autocomplete: "new-password", minLength: 12, maxLength: 256,
  });
  const email = element("input", undefined, {
    name: "email", type: "email", value: actor.email || "", maxLength: 254,
  });
  editor.append(
    roleInputs(actor.roles),
    label("Учётная запись включена", enabled),
    label("Email", email),
    label("Новый пароль", password),
  );
  const buttons = element("div", undefined, { className: "actions" });
  const canUseBot = actor.roles.some((role) => role === "editor" || role === "administrator");
  buttons.append(submitButton("Сохранить"));
  if (actor.enabled && actor.password_pending && actor.email) {
    buttons.append(button("Пригласить в веб-панель", async () => {
      const invitation = await api(`${path}/email-invitation`, "POST");
      showEmailResult(invitation.email_accepted);
    }));
  }

  if (actor.telegram_user_id !== null) {
    if (actor.enabled && canUseBot) {
      buttons.append(button("Уведомить в Telegram", async () => {
        const result = await api(
          `/telegram/accounts/${encodeURIComponent(actor.actor_id)}/notification`, "POST",
        );
        showTelegramResult(result.accepted);
      }));
    }
    buttons.append(button("Отвязать Telegram", async () => {
      if (!window.confirm(`Отвязать Telegram от ${actor.login}?`)) return;
      await api(path, "PATCH", { telegram_user_id: null });
      clearInvitation();
      await refresh();
      showStatus("Аккаунт Telegram отвязан.");
    }));
  } else if (actor.enabled && canUseBot) {
    buttons.append(
      button("Пригласить в Telegram", async () => {
        showInvitation(actor, await api(invitationPath(actor), "POST"));
      }),
      button("Отозвать приглашение", async () => {
        await api(invitationPath(actor), "DELETE");
        clearInvitation();
        showStatus("Приглашение отозвано.");
      }),
    );
  }
  editor.append(buttons);
  bindForm(editor, async (node) => {
    const fields = new FormData(node);
    const changes = { roles: selectedRoles(fields), enabled: enabled.checked, email: email.value.trim() || null };
    if (password.value) changes.password = password.value;
    await api(path, "PATCH", changes);
    password.value = "";
    clearInvitation();
    await refresh();
    showStatus("Пользователь обновлён.");
  });
  card.append(summary, editor);
  return card;
}

async function refresh() {
  const users = await api("/auth/actors");
  records().replaceChildren(...users.map(actorCard));
}

export async function mountUsers() {
  const add = document.querySelector("#add-actor");
  const channel = add.elements.channel;
  const candidates = document.querySelector("#telegram-candidates");
  const selector = add.elements.telegram_request_id;
  async function loadRequests() {
    const pending = await api("/telegram/access-requests");
    selector.replaceChildren(
      element("option", "Создать ссылку, если пользователь ещё не открыл бот", { value: "" }),
      ...pending.map((item) => element("option",
        item.username ? `${item.display_name} (@${item.username})` : item.display_name,
        { value: item.id })),
    );
  }
  const refreshRequests = document.querySelector("#refresh-telegram-candidates");
  refreshRequests.addEventListener("click", () => void action(refreshRequests, loadRequests));
  channel.addEventListener("change", () => {
    add.elements.email.required = channel.value === "email";
    candidates.hidden = channel.value === "email";
    if (!candidates.hidden) void action(refreshRequests, loadRequests);
  });
  bindForm(add, async (node) => {
    const fields = new FormData(node);
    const roles = selectedRoles(fields);
    if (channel.value === "telegram" && !roles.some((role) => role === "editor" || role === "administrator")) {
      throw new Error("Для бота выберите роль редактора или администратора.");
    }
    const result = await api("/auth/actors/invitations", "POST", {
      login: String(fields.get("login")).trim(),
      email: String(fields.get("email")).trim() || null,
      roles,
      channel: channel.value,
      ...(channel.value === "telegram" && selector.value
        ? { telegram_request_id: selector.value } : {}),
    });
    node.reset();
    node.elements.email.required = true;
    candidates.hidden = true;
    clearInvitation();
    await refresh();
    if (result.telegram) {
      showInvitation(result.actor, result.telegram);
      showStatus("Пользователь добавлен. Передайте ему ссылку на бот.");
    } else if (result.telegram_accepted !== null) {
      showTelegramResult(result.telegram_accepted);
    } else {
      showEmailResult(result.email_accepted);
    }
  });
  await refresh();
}
