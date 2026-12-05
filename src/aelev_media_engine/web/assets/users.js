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

async function invite(actor) {
  const invitation = await api(invitationPath(actor), "POST");
  const panel = document.querySelector("#invitation");
  const address = new URL(invitation.url);
  if (address.protocol !== "https:" || address.hostname !== "t.me") {
    throw new Error("Не удалось получить ссылку Telegram.");
  }
  panel.replaceChildren(
    element("h2", `Приглашение для ${actor.login}`),
    element("p", "Передайте ссылку пользователю лично."),
    externalLink(address.href),
    element("p", `Действует до ${new Date(invitation.expires_at).toLocaleString("ru")}`),
    button("Скрыть ссылку", clearInvitation),
  );
  panel.hidden = false;
  panel.scrollIntoView({ block: "nearest" });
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
  editor.append(
    roleInputs(actor.roles),
    label("Учётная запись включена", enabled),
    label("Новый пароль", password),
  );
  const buttons = element("div", undefined, { className: "actions" });
  buttons.append(submitButton("Сохранить"));

  if (actor.telegram_user_id !== null) {
    buttons.append(button("Отвязать Telegram", async () => {
      if (!window.confirm(`Отвязать Telegram от ${actor.login}?`)) return;
      await api(path, "PATCH", { telegram_user_id: null });
      clearInvitation();
      await refresh();
      showStatus("Аккаунт Telegram отвязан.");
    }));
  } else if (actor.enabled && actor.roles.includes("editor")) {
    buttons.append(
      button("Создать приглашение", () => invite(actor)),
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
    const changes = { roles: selectedRoles(fields), enabled: enabled.checked };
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
  bindForm(document.querySelector("#add-actor"), async (node) => {
    const fields = new FormData(node);
    await api("/auth/actors", "POST", {
      login: String(fields.get("login")).trim(),
      password: fields.get("password"),
      roles: selectedRoles(fields),
    });
    node.reset();
    clearInvitation();
    await refresh();
    showStatus("Пользователь добавлен.");
  });
  await refresh();
}
