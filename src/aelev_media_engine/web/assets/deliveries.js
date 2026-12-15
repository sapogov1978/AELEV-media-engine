import { api, bindForm, button, element, externalLink, form, label, languageName, showStatus, submitButton } from "./ui.js";
import { localList } from "./pagination.js";

const states = {
  pending: "Ожидает запуска", queued: "В очереди", running: "Выполняется",
  started: "Отправка началась", reserved: "Отправка началась", accepted: "Запрос принят", published: "Опубликовано",
  absent: "Публикация отсутствует", unknown: "Исход неизвестен", cancelled: "Отменено",
  dead_letter: "Попытки исчерпаны", succeeded: "Обработка завершена",
};

function localTime(instant, zone) {
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: zone, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit",
  }).formatToParts(new Date(instant));
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return values.year + "-" + values.month + "-" + values.day + "T" + values.hour + ":" + values.minute;
}

export function deliveryPanel(item, zone, refresh, editorialInstant) {
  const root = element("section", undefined, { className: "stack" });
  const path = "/distribution/" + encodeURIComponent(item.draft_id);
  const notice = element("p", undefined, { hidden: true });
  notice.setAttribute("role", "status");
  const controls = element("div", undefined, { className: "stack" });
  const list = localList({ title: "Отправки поста " + (item.title || item.draft_id), empty: "Отправок пока нет." });
  let version = 0;
  function message(text, failed = false) {
    notice.hidden = false;
    notice.textContent = text;
    notice.className = failed ? "inline-error" : "";
  }

  async function change(work, text) {
    try {
      await work();
    } catch (error) {
      message(error.message, true);
      return;
    }
    message(text);
    await refresh();
    showStatus(text);
  }

  function accountCard(schedule, target, attempt) {
    const account = element("article", undefined, { className: "card stack" });
    const url = attempt?.destination_url || target.url;
    const name = target ? target.platform_name + " · " + languageName(target.language) : url;
    const current = !attempt || schedule.approval_id === attempt.approval_id;
    const state = attempt?.cancelled_at ? "cancelled" : attempt?.attempt_state || attempt?.job_state || "pending";
    account.append(element("h3", name), externalLink(url), element("p", states[state] || state));
    if (!current) account.append(element("p", "Прежнее согласование"));
    if (attempt?.send_number) account.append(element("p", "Номер отправки · " + attempt.send_number));
    if (attempt?.rejection) account.append(element("p", attempt.rejection_message || "Причина отказа · " + attempt.rejection));
    if (attempt?.cancelled_at) return account;
    const actions = element("div", undefined, { className: "actions" });
    const endpoint = attempt ? path + "/automatic/" + encodeURIComponent(attempt.intent_id) : "";
    const expected = attempt && { attempt_id: attempt.attempt_id, send_number: attempt.send_number };
    if (target && current && !attempt?.attempt_id) {
      actions.append(button("Отменить отправку", async () => {
        if (!window.confirm("Отменить отправку только в этот канал? " + name + " · " + url)) return;
        const query = new URLSearchParams({ expected_approval_id: schedule.approval_id });
        await change(() => api(path + "/destinations/" + target.destination_id + "/automatic?" + query, "DELETE"),
          "Отправка отменена.");
      }, "quiet danger"));
    }
    if (attempt?.can_retry && current) actions.append(button("Повторить отправку", async () => {
      if (!window.confirm("Повторить отклонённую отправку в канал " + name + "?")) return;
      await change(() => api(endpoint + "/retry", "POST", expected), "Повтор поставлен в очередь.");
    }));
    if (attempt?.can_confirm) actions.append(button("Подтвердить публикацию", async () => {
      if (!window.confirm("Вы проверили, что пост виден в канале " + name + "?")) return;
      await change(() => api(endpoint + "/confirm", "POST", expected), "Публикация подтверждена.");
    }));
    if (attempt?.can_reconcile) {
      actions.append(button("Проверить результат", () => change(() => api(endpoint + "/reconcile", "POST", {}),
        "Проверка поставлена в очередь.")));
    }
    if (attempt?.can_verify_link) {
      const verify = form();
      const link = element("input", undefined, { type: "url", required: true, pattern: "https://.+", maxLength: 2048 });
      verify.append(label("Ссылка на опубликованный пост", link), submitButton("Проверить по ссылке"));
      bindForm(verify, () => change(() => api(endpoint + "/reconcile", "POST", {
        publication_url: link.value.trim(),
      }), "Ссылка передана на проверку."));
      account.append(verify);
    }
    account.append(actions);
    return account;
  }

  async function load() {
    const current = ++version;
    controls.replaceChildren();
    message("Проверяем расписание…");
    try {
      const [schedule, attempts] = await Promise.all([api(path + "/schedule"), api(path + "/automatic")]);
      if (current !== version) return;
      if (schedule.approval_id !== item.approval_id) throw new Error("Согласование изменилось. Обновите список.");
      const targets = new Map(schedule.automatic_targets.map((target) => [target.destination_id, target]));
      const entries = [];
      const active = attempts.filter((entry) => entry.approval_id === schedule.approval_id);
      for (const entry of active) {
        entries.push(accountCard(schedule, targets.get(entry.destination_id), entry));
        targets.delete(entry.destination_id);
      }
      for (const target of targets.values()) entries.push(accountCard(schedule, target, null));
      for (const previous of attempts.filter((entry) => entry.approval_id !== schedule.approval_id)) {
        entries.push(accountCard(schedule, null, previous));
      }
      for (const previous of schedule.destinations || []) {
        const history = element("article", undefined, { className: "card stack" });
        history.append(element("h3", previous.platform + " · " + languageName(previous.language)),
          element("p", "История ручной отправки · " + (states[previous.state] || previous.state)),
          externalLink(previous.url));
        if (previous.publication_url) history.append(externalLink(previous.publication_url));
        entries.push(history);
      }
      controls.replaceChildren(element("p", "Показаны отправки по всем площадкам этого поста."));
      const pending = schedule.automatic_targets.filter((target) =>
        !active.some((entry) => entry.destination_id === target.destination_id && (entry.attempt_id || entry.cancelled_at)));
      if (pending.length > 1) controls.append(button("Отменить все ожидающие отправки", async () => {
        const channels = pending.map((target) => target.platform_name + " · " + languageName(target.language));
        if (!window.confirm("Отменить отправки по всем перечисленным каналам?\n" + channels.join("\n"))) return;
        await change(() => api(path + "/cancel-pending", "POST", {
          approval_id: schedule.approval_id, destination_ids: pending.map((target) => target.destination_id),
        }), "Ожидающие отправки отменены.");
      }, "quiet danger"));
      if (schedule.source_removed) controls.append(element("p", "Источник удалён. Оставшиеся отправки отменены."));
      else if (!schedule.approval_current) controls.append(element("p", "Согласование устарело. Проверьте пост."));
      const started = active.some((entry) => ["reserved", "accepted", "published", "unknown"].includes(entry.attempt_state));
      if (item.kind === "own" && schedule.scheduled_at && schedule.approval_current && !started && pending.length) {
        const edit = form({ className: "inspection-filters" });
        const time = element("input", undefined, { type: "datetime-local", name: "release",
          value: localTime(schedule.scheduled_at, zone), required: true });
        edit.append(label("Время для всех площадок · " + zone, time), submitButton("Перенести выпуск"));
        bindForm(edit, () => change(async () => {
          const instant = editorialInstant(time.value, zone);
          if (Date.parse(instant) <= Date.now()) throw new Error("Выберите будущее время выпуска.");
          await api(path + "/schedule", "PUT", { approval_id: schedule.approval_id,
            expected_scheduled_at: schedule.scheduled_at, scheduled_at: instant });
        }, "Время выпуска изменено."));
        controls.append(edit);
      }
      if (schedule.expires_at) controls.append(element("p", "Срок выпуска · " +
        new Date(schedule.expires_at).toLocaleString("ru", { timeZone: zone }) + " · " + zone));
      list.show(entries);
      controls.append(list.root);
      notice.hidden = true;
    } catch (error) {
      if (current === version) message(error.message, true);
    }
  }
  const trigger = button("Расписание и отправки", async () => {
    await load();
    trigger.textContent = "Обновить отправки";
  });
  root.append(trigger, notice, controls);
  return root;
}
