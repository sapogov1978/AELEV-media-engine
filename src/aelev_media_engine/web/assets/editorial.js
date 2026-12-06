import { api, bindForm, button, can, element, externalLink, form, label, languages, records, showStatus, submitButton } from "./ui.js";
import { deliveryDetails, editorialInstant, timeText } from "./distribution.js";

const kinds = { own: "Свой пост", external: "Внешний материал", development: "Новость AELEV" };
const reviewStates = {
  missing: "Текст готовится", stale: "Требуется новый перевод", pending: "Проверяем факты",
  optional: "Проверка по запросу", passed: "Факты проверены", warning: "Есть замечания",
  failed: "Требуется правка",
};
const findingLabels = { passed: "Подтверждено", warning: "Не подтверждено", failed: "Опровергнуто" };
const reportLabels = { passed: "Проверка завершена", warning: "Есть замечания", failed: "Требуется правка" };
const forwardStates = {
  queued: "В очереди", preparing: "Готовим комментарий", ready: "Комментарий готов",
  blocked: "Обработка источника ограничена", unavailable: "Оригинал недоступен",
  article_unavailable: "Статья недоступна", needs_editor: "Нужен комментарий редактора",
  failed: "Подготовка не завершилась", expired: "Срок актуальности истёк",
  missing_link: "Нужна ссылка на оригинал", awaiting_comment: "Ждёт комментария",
};
const queueStates = {
  preparation_pending: "Готовится", preparation_failed: "Ошибка подготовки",
  filtered_out: "Пропущено после отбора", not_selected: "Ждёт оценки",
  review_pending: "Ждёт согласования", reviewed: "Тексты согласованы", rejected: "На доработке",
  release_started: "Выпуск начался", expired: "Срок публикации прошёл",
  date_unknown: "Дата оригинала неизвестна", future: "Дата ещё не наступила",
  source_unavailable: "Источник недоступен",
};
const blockers = {
  material_language_required: "Укажите язык материала.", choose_destinations: "Ждёт выбора площадок.",
  unavailable_platforms: "Ждёт доступных площадок.", duplicate_destinations: "Выберите разные аккаунты.",
  review_pending: "Ждёт согласования текстов.", expired: "Срок публикации прошёл.",
  source_unavailable: "Источник недоступен.", automatic_route_unavailable: "Ждёт автоматического маршрута.",
};
const PAGE = 12;
const field = (node, name) => String(new FormData(node).get(name) ?? "").trim();
const fieldInput = (name, value = "", settings = {}) => element("input", undefined, { name, value, ...settings });

function select(name, options, value, settings = {}) {
  const node = element("select", undefined, { name, ...settings });
  for (const [key, title] of Object.entries(options)) {
    node.append(element("option", title, { value: key }));
  }
  node.value = value;
  return node;
}

function card(title) {
  const section = element("section", undefined, { className: "card stack" });
  section.append(element("h2", title));
  return section;
}

function actions(...controls) {
  const row = element("div", undefined, { className: "editorial-actions" });
  row.append(...controls);
  return row;
}

function copy(text) {
  return element("p", text, { className: "editorial-copy" });
}

function disclosure(title, content) {
  const node = element("details", undefined, { className: "card stack" });
  node.append(element("summary", title), content);
  return node;
}

function choiceForm(title, controls, submit, change) {
  const node = form();
  node.append(...controls, actions(submitButton(submit)));
  bindForm(node, change);
  return disclosure(title, node);
}

function textForm(title, submit, onSave, original = {}, extra = []) {
  const node = form();
  const language = original.language
    ? fieldInput("language", original.language, { type: "hidden" })
    : label("Язык текста", select("language", languages, "ru", { required: true }));
  node.append(
    ...extra,
    language,
    label("Заголовок", fieldInput("title", original.title || "", { maxLength: 300 })),
    label("Текст", element("textarea", undefined, {
      name: "text", value: original.text || "", required: true, maxLength: 100000,
      className: "editorial-text",
    })),
    actions(submitButton(submit)),
  );
  let last, requestKey;
  bindForm(node, async (current) => {
    const data = {
      language: field(current, "language"), title: field(current, "title") || null,
      text: field(current, "text"),
    };
    const identity = JSON.stringify([...new FormData(current)]);
    if (identity !== last) {
      requestKey = crypto.randomUUID();
      last = identity;
    }
    await onSave(data, current, requestKey);
  });
  return disclosure(title, node);
}

function counter(items, offset, reload) {
  const buttons = [];
  if (offset) buttons.push(button("Назад", () => reload(offset - PAGE)));
  if (items.length > PAGE) buttons.push(button("Далее", () => reload(offset + PAGE)));
  return actions(...buttons);
}

function image(draft) {
  if (!draft.image) return null;
  const allowed = new URL(draft.image.url, location.origin);
  if (allowed.origin !== location.origin || !allowed.pathname.startsWith("/api/v1/content/")) {
    return null;
  }
  return element("img", undefined, { src: allowed.href, alt: "Фото публикации", className: "editorial-media" });
}

function materialControls(draft, refresh) {
  const path = `/content/${encodeURIComponent(draft.id)}`;
  const result = [];
  if (draft.kind === "external") {
    const language = select("language", {
      "": "Определить по источнику", en: "Английский", ru: "Русский", sr: "Сербский",
    }, draft.material_language || "");
    const available = { en: Object.keys(languages), ru: ["ru"], sr: ["sr-Latn"] };
    const current = available[draft.material_language] || [];
    const all = fieldInput("all", "", {
      type: "checkbox", checked: !current.length || draft.release_languages.length === current.length,
    });
    const list = element("fieldset", undefined, { className: "roles" });
    list.append(element("legend", "Языки выпуска"));
    const checkboxes = new Map();
    for (const [value, title] of Object.entries(languages)) {
      const checkbox = fieldInput("release", value, {
        type: "checkbox", checked: draft.release_languages.includes(value),
      });
      checkboxes.set(value, checkbox);
      list.append(label(title, checkbox));
    }
    function updateOptions() {
      for (const [value, checkbox] of checkboxes) {
        checkbox.disabled = all.checked || !available[language.value]?.includes(value);
      }
    }
    language.addEventListener("change", updateOptions);
    all.addEventListener("change", updateOptions);
    updateOptions();
    result.push(choiceForm("Язык и ссылка на статью", [
      label("Язык материала", language),
      label("Ссылка на статью", fieldInput("article", draft.article_url || "", { type: "url" })),
      label("Все доступные языки", all), list,
    ], "Сохранить", async (node) => {
      const chosen = new FormData(node).getAll("release");
      if (!all.checked && !chosen.length) throw new Error("Выберите хотя бы один язык выпуска.");
      await api(`${path}/material`, "PUT", {
        version: draft.version, material_language: field(node, "language") || null,
        article_url: field(node, "article") || null,
        release_languages: all.checked ? null : chosen,
      });
      await refresh();
    }));
  }
  const photo = image(draft);
  if (photo) result.push(photo);
  if (draft.kind === "own") {
    result.push(choiceForm(draft.image ? "Заменить фото" : "Добавить фото", [
      label("Фото PNG или JPEG", fieldInput("image", "", {
        type: "file", accept: "image/png,image/jpeg", required: true,
      })),
    ], "Сохранить фото", async (node) => {
      await api(`${path}/image?version=${draft.version}`, "PUT", new FormData(node));
      await refresh();
    }));
  } else if (draft.kind === "external") {
    result.push(actions(button("Получить фото оригинала", async () => {
      await api(`${path}/image/original?version=${draft.version}`, "POST");
      await refresh();
    })));
  }
  if (draft.image) result.push(actions(button("Убрать фото", async () => {
    await api(`${path}/image?version=${draft.version}`, "DELETE");
    await refresh();
  })));
  return result;
}

function reviewVersions(draft, review) {
  return Object.entries(review.languages).filter(([lang]) => review.stage !== "original" || lang === draft.language);
}

function factReportPanel(versions) {
  const reports = versions.filter(([, item]) => item.report?.presentation);
  if (!reports.length) return null;
  const area = card("Проверка фактов");
  area.id = "fact-report";
  for (const [lang, item] of reports) {
    const { verdict, findings } = item.report.presentation;
    const counts = { passed: 0, warning: 0, failed: 0 };
    for (const finding of findings) counts[finding.verdict]++;
    const group = element("section", undefined, { className: "stack" });
    group.append(element("h3", `${languages[lang]} · ${reportLabels[verdict]}`));
    if (!findings.length) {
      group.append(copy("Проверка не дала выводов по конкретным утверждениям."));
      area.append(group);
      continue;
    }
    const totals = element("ul", undefined, { className: "fact-counts" });
    for (const [state, title] of Object.entries(findingLabels)) {
      totals.append(element("li", `${title} · ${counts[state]}`));
    }
    group.append(totals);
    for (const finding of findings) {
      const detail = element("details", undefined, { className: "fact-finding" });
      detail.append(element("summary", `${findingLabels[finding.verdict]} · ${finding.assertion}`));
      const body = element("div", undefined, { className: "stack" });
      if (finding.note) body.append(copy(finding.note));
      const sources = element("ul");
      for (const address of finding.evidence_urls) {
        let url;
        try {
          url = new URL(address);
        } catch {
          continue;
        }
        if (url.protocol !== "https:" || url.username || url.password || url.port) continue;
        const source = element("li");
        source.append(element("a", url.hostname.replace(/^www\./, ""), {
          href: url.href, target: "_blank", rel: "noopener noreferrer",
        }));
        sources.append(source);
      }
      if (sources.childElementCount) body.append(element("strong", "Источники"), sources);
      if (body.childElementCount) {
        detail.append(body);
        group.append(detail);
      } else {
        group.append(copy(`${findingLabels[finding.verdict]} · ${finding.assertion}`));
      }
    }
    area.append(group);
  }
  return area;
}

function reviewPanel(draft, review, refresh, versions, hasReport) {
  const original = review.stage === "original";
  const heading = original && draft.kind === "external" ? "Комментарий" : "Тексты публикации";
  const area = card(heading);
  for (const [lang, item] of versions) {
    area.append(element("h3", `${languages[lang]} · ${reviewStates[item.state]}`));
    if (item.title) area.append(element("strong", item.title));
    if (item.text) area.append(copy(item.text));
  }
  if (hasReport) area.append(element("a", "Смотреть проверку фактов", { href: "#fact-report" }));
  const decision = review.decision || review.original_decision;
  if (decision?.decision === "rejected") area.append(copy(`На доработке. ${decision.reason}`));
  if (!can("approve_publication") || review.decision?.decision === "accepted") return area;
  const ready = versions.every(([, item]) => ["optional", "passed", "warning"].includes(item.state))
    && (draft.kind !== "external" || draft.material_language);
  const warning = versions.some(([, item]) => item.state === "warning");
  const node = form();
  const reason = element("textarea", undefined, { name: "reason", maxLength: 2000, required: true });
  let pendingDecision;
  node.hidden = true;
  node.append(label("Причина решения", reason), actions(submitButton("Сохранить"), button("Отмена", () => {
    node.hidden = true;
    reason.value = "";
  })));
  const save = async (accepted, citations, explanation) => {
    await api(`/content/${encodeURIComponent(draft.id)}/review`, "POST", {
      expected_version: review.version, expected_review_token: review.review_token,
      decision: accepted ? "accepted" : "rejected", reason: explanation,
      include_fact_citations: citations,
    });
    await refresh();
    showStatus(accepted && original ? "Комментарий согласован. Приложение подготовит переводы." : "Решение сохранено.");
  };
  const apply = async (accepted, citations) => {
    if (accepted && (!warning || citations === false)) return save(accepted, citations, null);
    pendingDecision = { accepted, citations };
    node.hidden = false;
    reason.value = "";
    reason.focus();
  };
  bindForm(node, () => {
    const explanation = reason.value.trim();
    if (!explanation) throw new Error("Укажите причину решения.");
    return save(pendingDecision.accepted, pendingDecision.citations, explanation);
  });
  const choices = [];
  if (ready) {
    choices.push(button("Согласовать", () => apply(true, true), "primary"));
    if (draft.kind === "external") {
      choices.push(button("Согласовать без публикации фактчекинга", () => apply(true, false)));
    }
  }
  choices.push(button("Не согласовано", () => apply(false, null)));
  area.append(actions(...choices), node);
  return area;
}

function releasePanel(draft, review, preview, refresh, timeZone) {
  const area = card("Предпросмотр выпуска");
  const path = `/approvals/${encodeURIComponent(draft.id)}`;
  const photo = image(preview);
  if (photo) area.append(photo);
  for (const [lang, item] of Object.entries(preview.languages)) {
    if (!item.text) continue;
    area.append(element("h3", languages[lang]));
    if (item.title) area.append(element("strong", item.title));
    area.append(copy(item.text));
    if (preview.source) area.append(externalLink(preview.source.url));
    if (preview.tags.length) area.append(copy(preview.tags.join(" ")));
  }
  const selected = new Set(preview.selected_platform_names);
  const platforms = [...new Set([...preview.available_platform_names, ...selected])];
  if (platforms.length) {
    const controls = platforms.map((name) => label(
      name, fieldInput("platform", name, { type: "checkbox", checked: selected.has(name) }),
    ));
    const scope = element("fieldset", undefined, { className: "roles" });
    scope.append(element("legend", "Точный выбор языковых аккаунтов"));
    const byAccount = new Map();
    for (const route of preview.available_automatic_routes) {
      byAccount.set(route.destination_id, route);
      scope.append(label(`${route.platform_name} · ${languages[route.language]}`,
        fieldInput("account", route.destination_id, {
          type: "checkbox", checked: preview.selected_automatic_routes[route.destination_id] === route.route_id,
        })));
    }
    if (byAccount.size) {
      controls.push(scope, copy("Без точного выбора используются все доступные аккаунты выбранной площадки."));
    }
    area.append(choiceForm("Выбрать площадки", controls, "Сохранить выбор", async (node) => {
      const names = new FormData(node).getAll("platform");
      const selectedAccounts = new FormData(node).getAll("account");
      const preserved = Object.entries(preview.selected_automatic_routes).filter(([destination]) =>
        !byAccount.has(destination)
        && preview.targets.some((target) => target.destination_id === destination && names.includes(target.platform_name))
      );
      await api(`${path}/destinations`, "PUT", {
        expected_version: preview.selection_version, platform_names: names,
        automatic_routes: Object.fromEntries([
          ...preserved,
          ...selectedAccounts.map((id) => byAccount.get(id))
            .filter((route) => names.includes(route.platform_name))
            .map((route) => [route.destination_id, route.route_id]),
        ]),
      });
      await refresh();
    }));
  }
  for (const target of preview.targets) {
    area.append(copy(`${target.platform_name} · ${languages[target.language]}`), externalLink(target.url));
  }
  if (preview.blocker) area.append(copy(blockers[preview.blocker] || "Проверьте условия выпуска."));
  if (preview.approval?.current) area.append(copy("Пост в очереди."));
  const ready = review.decision?.decision === "accepted" && review.version === preview.draft_version;
  const canQueue = ready && !preview.approval?.current && (
    !preview.blocker || ["choose_destinations", "unavailable_platforms", "automatic_route_unavailable"].includes(preview.blocker)
  );
  if (canQueue) {
    const time = draft.kind === "own" ? fieldInput("time", "", { type: "datetime-local" }) : null;
    if (time) area.append(label(`Дата и время выпуска · ${timeZone}`, time));
    const confirm = button("Согласовать выпуск", async () => {
      await api(path, "POST", {
        expected_preview_token: preview.preview_token,
        scheduled_at: editorialInstant(time?.value, timeZone),
      });
      await refresh();
      showStatus("Пост в очереди.");
    }, "primary");
    if (preview.image) {
      const state = copy("Загружаем фото выпуска.");
      state.setAttribute("role", "status");
      const updatePhoto = () => {
        confirm.disabled = !photo?.complete || !photo.naturalWidth;
        state.hidden = !confirm.disabled;
        const unavailable = !photo || (photo.complete && !photo.naturalWidth);
        if (unavailable) state.textContent = "Фото выпуска недоступно. Откройте предпросмотр снова.";
      };
      photo?.addEventListener("load", updatePhoto);
      photo?.addEventListener("error", updatePhoto);
      updatePhoto();
      area.append(state);
    }
    area.append(actions(confirm));
  }
  return area;
}

export async function mountEditorial() {
  const area = records();
  let generation = 0;

  async function open(id) {
    const current = ++generation;
    const encoded = encodeURIComponent(id);
    const draft = await api(`/content/${encoded}`);
    const canApprove = can("approve_publication");
    const [review, preview, tagItems, quota] = await Promise.all([
      api(`/content/${encoded}/review`),
      canApprove ? api(`/approvals/${encoded}`) : null,
      draft.can_edit ? api("/tags") : [],
      canApprove ? api("/distribution/external-quota") : null,
    ]);
    if (current !== generation) return;
    const refresh = () => open(id);
    const info = card(draft.title || "Черновик без заголовка");
    info.append(copy(kinds[draft.kind]));
    if (draft.source_url) info.append(externalLink(draft.source_url));
    if (draft.can_edit) {
      for (const [language, item] of Object.entries(review.languages)) {
        if (item.text === null && language !== draft.language && review.stage === "original") continue;
        const title = item.text === null ? "Добавить перевод" : "Изменить текст";
        info.append(textForm(`${title} · ${languages[language]}`, "Сохранить", async (body) => {
          await api(`/content/${encoded}`, "PATCH", { ...body, version: draft.version });
          await refresh();
        }, { ...item, language }));
      }
      info.append(...materialControls(draft, refresh));
    }
    if (tagItems.length) info.append(choiceForm("Хештеги", tagItems.map((tag) => label(
      tag.name, fieldInput("tag", tag.name, { type: "checkbox", checked: draft.tags.includes(tag.name) }),
    )), "Сохранить теги", async (node) => {
      await api(`/content/${encoded}/tags`, "PUT", {
        version: draft.version, tags: new FormData(node).getAll("tag"),
      });
      await refresh();
    }));
    if (canApprove && draft.kind === "development") info.append(actions(button("Проверить факты", async () => {
      await api(`/content/${encoded}/fact-check`, "POST");
      await refresh();
    })));
    const visibleVersions = reviewVersions(draft, review);
    const factReport = factReportPanel(visibleVersions);
    const panels = [actions(button("К списку", () => list())), info,
      reviewPanel(draft, review, refresh, visibleVersions, Boolean(factReport))];
    if (factReport) panels.push(factReport);
    if (preview) panels.push(releasePanel(draft, review, preview, refresh, quota.timezone));
    if (preview?.approval) {
      panels.push(await deliveryDetails(draft.id, refresh, draft.kind === "own", quota.timezone));
      if (current !== generation) return;
    }
    area.replaceChildren(...panels);
  }

  function create() {
    return textForm("Новый пост", "Создать черновик", async (data, _node, key) => {
      const draft = await api("/content", "POST", data, { "Idempotency-Key": key });
      await open(draft.id);
    });
  }

  function tabs() {
    const items = [button("Черновики", () => list())];
    if (can("manage_sources")) items.push(
      button("Рекомендации", () => inbox("editorial")), button("Ручной разбор", () => inbox("manual")),
    );
    if (can("manage_publications")) items.push(
      button("Пересылки", () => forwards()), button("Новости разработки", () => queue("development")),
      button("Внешняя очередь", () => queue("external")),
    );
    return actions(...items);
  }

  async function list(offset = 0, search = "") {
    const current = ++generation;
    const query = new URLSearchParams({ limit: PAGE + 1, offset, ...(search ? { search } : {}) });
    const items = await api("/content?" + query);
    if (current !== generation) return;
    const searchForm = form();
    searchForm.append(label("Поиск по заголовку", fieldInput("search", search, { maxLength: 120 })),
      actions(submitButton("Найти")));
    bindForm(searchForm, (node) => list(0, field(node, "search")));
    const rows = items.slice(0, PAGE).map((item) => {
      const line = card(item.title || "Черновик без заголовка");
      line.append(copy(`${kinds[item.kind]} · ${languages[item.language]}`),
        actions(button("Открыть черновик", () => open(item.id))));
      return line;
    });
    area.replaceChildren(tabs(), ...(can("create_content") ? [create()] : []), searchForm,
      ...(rows.length ? rows : [copy("Черновиков пока нет.")]),
      counter(items, offset, (next) => list(next, search)));
  }

  async function inbox(view, offset = 0) {
    const current = ++generation;
    const items = await api(`/content/inbox?view=${view}&limit=${PAGE + 1}&offset=${offset}`);
    if (current !== generation) return;
    const cards = items.slice(0, PAGE).map((item) => {
      const row = card(item.source_name);
      row.append(externalLink(item.url));
      if (item.selection_reason) row.append(copy(item.selection_reason));
      if (item.candidate_status === "pending") {
        const decision = async (value) => {
          await api(`/content/inbox/${encodeURIComponent(item.id)}/decision`, "PUT", { decision: value });
          await inbox(view, offset);
        };
        row.append(actions(button("Взять в работу", () => decision("accepted")), button("Отклонить", () => decision("rejected"))));
      } else {
        row.append(textForm("Написать комментарий", "Сохранить и проверить", async (body, _node, key) => {
          const draft = await api("/content/from-source", "POST", { ...body, source_revision_id: item.id },
            { "Idempotency-Key": key });
          await open(draft.id);
        }));
      }
      return row;
    });
    area.replaceChildren(tabs(), ...(cards.length ? cards : [copy("Материалов пока нет.")]),
      counter(items, offset, (next) => inbox(view, next)));
  }

  async function forwards(offset = 0) {
    const current = ++generation;
    const path = "/content/inbox/telegram";
    const items = await api(`${path}?limit=${PAGE + 1}&offset=${offset}`);
    if (current !== generation) return;
    const canCreate = can("create_content");
    const add = canCreate ? [choiceForm("Добавить сообщение Telegram", [
      label("Ссылка на сообщение", fieldInput("url", "", { type: "url", required: true })),
    ], "Взять в работу", async (node) => {
      await api(path, "POST", { url: field(node, "url") });
      await forwards();
      showStatus("Материал принят.");
    })] : [];
    const cards = items.slice(0, PAGE).map((item) => {
      const row = card(item.source_name || "Сообщение Telegram");
      row.append(copy(forwardStates[item.status]), copy(timeText(item.published_at)));
      if (item.url) row.append(externalLink(item.url));
      if (item.draft_id) row.append(actions(button("Открыть черновик", () => open(item.draft_id))));
      else if (canCreate && item.url && item.status !== "expired") row.append(textForm(
        "Написать свой комментарий", "Сохранить и проверить", async (body) => {
          const draft = await api(`${path}/${encodeURIComponent(item.id)}/draft`, "POST", body);
          await open(draft.id);
        },
      ));
      return row;
    });
    area.replaceChildren(tabs(), ...add, actions(button("Обновить", () => forwards(offset))),
      ...(cards.length ? cards : [copy("Пересылок пока нет.")]), counter(items, offset, forwards));
  }

  async function queue(kind, offset = 0) {
    const current = ++generation;
    const result = await api(`/content/${kind}?limit=${PAGE + 1}&offset=${offset}`);
    if (current !== generation) return;
    if (result.blocked_by) {
      showStatus("Более новые новости ждут решения по первой записи.");
    }
    const rows = result.items.slice(0, PAGE).map((item) => {
      const row = card(item.title || item.source_name || kinds[kind]);
      row.append(copy(queueStates[item.state] || "Ожидает обработки."));
      if (item.url) row.append(externalLink(item.url));
      if (item.draft_id) row.append(actions(button("Открыть черновик", () => open(item.draft_id))));
      return row;
    });
    area.replaceChildren(tabs(), ...(rows.length ? rows : [copy("Очередь пуста.")]),
      counter(result.items, offset, (next) => queue(kind, next)));
  }

  const target = new URLSearchParams(location.search).get("post");
  if (target) await open(target);
  else await list();
}
