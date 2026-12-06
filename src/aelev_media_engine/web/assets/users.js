import {
  api, bindForm, button, chip, element, externalLink, form, label, records, showStatus, submitButton,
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
  panel.replaceChildren(
    element("h2", `Приглашение для ${actor.telegram_username ? "@" + actor.telegram_username : actor.login}`),
    element("p", "Передайте ссылку пользователю лично."),
    element("p", `Действует до ${new Date(invitation.expires_at).toLocaleString("ru")}`),
    button("Скопировать ссылку", async () => {
      await navigator.clipboard.writeText(address.href);
      showStatus("Ссылка скопирована.");
    }),
    button("Скрыть ссылку", clearInvitation),
  );
  if (actor.telegram_username) {
    const chat = new URL(`https://t.me/${encodeURIComponent(actor.telegram_username)}`);
    chat.searchParams.set("text", `Приглашение в AELEV Media Engine\n${address.href}`);
    const link = externalLink(chat.href);
    link.textContent = `Открыть чат с @${actor.telegram_username}`;
    panel.insertBefore(link, panel.querySelector("button"));
  }
  panel.hidden = false;
  panel.scrollIntoView({ block: "nearest" });
}

function emailResult(accepted) {
  return accepted
    ? "Почтовый сервис принял приглашение."
    : "Почтовый сервис не подтвердил отправку. Повторите отправку из карточки пользователя.";
}

function telegramResult(accepted) {
  return accepted
    ? "Telegram принял уведомление о доступе."
    : "Telegram не подтвердил отправку. Уведомление можно отправить из карточки пользователя.";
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
  const telegramUsername = element("input", undefined, {
    name: "telegram_username", value: actor.telegram_username ? `@${actor.telegram_username}` : "",
    maxLength: 33, pattern: "@?[A-Za-z0-9_]{1,32}", readOnly: actor.telegram_user_id !== null,
    placeholder: "@username",
  });
  editor.append(
    roleInputs(actor.roles),
    label("Учётная запись включена", enabled),
    label("Email", email),
    label("Имя пользователя Telegram", telegramUsername),
    label("Новый пароль", password),
  );
  const buttons = element("div", undefined, { className: "actions" });
  const canUseBot = actor.roles.some((role) => role === "editor" || role === "administrator");
  buttons.append(submitButton("Сохранить"));
  if (actor.enabled && !actor.password_pending && actor.email) {
    buttons.append(button("Уведомить по email", async () => {
      const invitation = await api(`${path}/email-invitation`, "POST");
      showStatus(emailResult(invitation.email_accepted), !invitation.email_accepted);
    }));
  }

  if (actor.telegram_user_id !== null) {
    if (actor.enabled && canUseBot) {
      buttons.append(button("Уведомить в Telegram", async () => {
        const result = await api(
          `/telegram/accounts/${encodeURIComponent(actor.actor_id)}/notification`, "POST",
        );
        showStatus(telegramResult(result.accepted), !result.accepted);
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
    if (!telegramUsername.readOnly) changes.telegram_username = telegramUsername.value.trim() || null;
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
  bindForm(add, async (node) => {
    const fields = new FormData(node);
    const email = String(fields.get("email")).trim() || null;
    const username = String(fields.get("telegram_username")).trim() || null;
    if (!email && !username) throw new Error("Укажите email или имя пользователя Telegram.");
    const roles = selectedRoles(fields);
    if (username && !roles.some((role) => role === "editor" || role === "administrator")) {
      throw new Error("Для бота выберите роль редактора или администратора.");
    }
    const result = await api("/auth/actors/invitations", "POST", {
      login: String(fields.get("login")).trim(),
      password: fields.get("password"),
      email,
      telegram_username: username,
      roles,
    });
    node.reset();
    clearInvitation();
    await refresh();
    const notices = [`Пользователь ${result.actor.login} добавлен. Передайте ему логин и пароль лично.`];
    if (result.email_error) notices.push(result.email_error);
    if (result.telegram_error) notices.push(result.telegram_error);
    if (result.email_accepted !== null) notices.push(emailResult(result.email_accepted));
    if (result.telegram_accepted !== null) notices.push(telegramResult(result.telegram_accepted));
    if (result.telegram) {
      showInvitation(result.actor, result.telegram);
      notices.push("Передайте приглашение в личном чате Telegram.");
    }
    showStatus(notices.join(" "), Boolean(result.email_error || result.telegram_error)
      || result.email_accepted === false || result.telegram_accepted === false);
  });
  await refresh();
}
