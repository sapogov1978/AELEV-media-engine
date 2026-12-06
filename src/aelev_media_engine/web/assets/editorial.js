import { action, api, bindForm, button, can, element, externalLink, form, label, languages, records, showStatus, submitButton } from "./ui.js";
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
const sourceGroups = {
  internal: "Посты из внутренних источников", external: "Посты из внешних источников",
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
  if (title) return disclosure(title, node);
  node.classList.add("card");
  return node;
}

function counter(items, offset, reload, suffix = "") {
  const buttons = [];
  if (offset) buttons.push(button(`Назад${suffix}`, () => reload(offset - PAGE)));
  if (items.length > PAGE) buttons.push(button(`Далее${suffix}`, () => reload(offset + PAGE)));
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

function reviewPanel(draft, review, refresh, versions, hasReport, canDecide) {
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
  if (!canDecide || review.decision?.decision === "accepted") return area;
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

function releasePanel(draft, review, preview, refresh, afterApproval, timeZone, canChange) {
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
  if (canChange && platforms.length) {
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
  const canQueue = canChange && ready && !preview.approval?.current && (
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
      await afterApproval();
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

function showReviewPresence(badge, presence, acquired = presence?.mine) {
  const message = presence && (acquired ? "Вы взяли в работу"
    : presence.mine ? "У вас уже открыт обзор" : `В работе у ${presence.editor}`);
  badge.hidden = !message;
  if (badge.textContent !== (message || "")) badge.textContent = message || "";
  badge.closest(".card").classList.toggle("editorial-in-review", Boolean(presence));
}

export async function mountEditorial() {
  const area = records();
  let generation = 0;
  let source = "internal";
  let search = "";
  let reviewSession;
  let timer;
  let feedFilters = { platform_id: "", from_date: "", to_date: "", search: "" };

  function endReview() {
    const previous = reviewSession;
    reviewSession = undefined;
    if (!previous) return;
    const release = () => api(`${previous.path}?workspace_id=${previous.workspaceId}`,
      "DELETE", undefined, {}, { keepalive: true }).catch(() => {});
    if (previous.pending) {
      return previous.pending.then((result) => {
        if (previous.acquired || result.acquired) return release();
      }, () => previous.acquired ? release() : undefined);
    }
    if (previous.acquired) return release();
  }
  window.addEventListener("pagehide", () => {
    generation += 1;
    clearInterval(timer);
    void endReview();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) location.reload();
  });

  async function presenceFor(ids) {
    const search = new URLSearchParams(ids.map((id) => ["draft_id", id]));
    const rows = await api(`/content/review-sessions?${search}`);
    return new Map(rows.map((row) => [row.draft_id, row]));
  }

  async function claim(workspace) {
    workspace.pending ??= api(workspace.path, "PUT", { workspace_id: workspace.workspaceId });
    try {
      const result = await workspace.pending;
      workspace.acquired = result.acquired;
      return result;
    } finally {
      workspace.pending = undefined;
    }
  }

  async function open(id, tryClaim = true) {
    const current = ++generation;
    clearInterval(timer);
    if (reviewSession?.id !== id) await endReview();
    if (current !== generation) return;
    try {
      await renderDraft(id, current, tryClaim);
    } catch (error) {
      if (current === generation) await endReview();
      throw error;
    }
  }

  async function renderDraft(id, current, tryClaim) {
    const encoded = encodeURIComponent(id);
    const draft = await api(`/content/${encoded}`);
    if (current !== generation) return;
    const canApprove = can("approve_publication");
    const canReview = draft.can_edit || canApprove;
    if (canReview) {
      reviewSession ??= { id, workspaceId: crypto.randomUUID(), path: `/content/${encoded}/review-session` };
    }
    const workspace = reviewSession;
    const status = canReview && tryClaim ? await claim(workspace)
      : { presence: (await presenceFor([id])).get(id), acquired: false };
    if (current !== generation) return;
    const editable = draft.can_edit && status.acquired;
    const canDecide = canApprove && status.acquired;
    const [review, preview, tagItems, quota] = await Promise.all([
      api(`/content/${encoded}/review`),
      canApprove ? api(`/approvals/${encoded}`) : null,
      editable ? api("/tags") : [],
      canApprove ? api("/distribution/external-quota") : null,
    ]);
    if (current !== generation) return;
    if (draft.kind !== "own") {
      const group = draft.kind === "external" ? "external" : "internal";
      if (source !== group) search = "";
      source = group;
    }
    const refresh = () => open(id);
    const info = card(draft.title || "Черновик без заголовка");
    const badge = element("p", undefined, { className: "editorial-review-badge" });
    badge.setAttribute("aria-live", "polite");
    info.append(badge, copy(kinds[draft.kind]));
    showReviewPresence(badge, status.presence, status.acquired);
    let take;
    if (canReview && !status.acquired) {
      take = button("Взять в работу", () => open(id));
      take.disabled = Boolean(status.presence);
      info.append(actions(take));
    }
    if (draft.source_url) info.append(externalLink(draft.source_url));
    if (editable) {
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
    if (canDecide && draft.kind === "development") info.append(actions(button("Проверить факты", async () => {
      await api(`/content/${encoded}/fact-check`, "POST");
      await refresh();
    })));
    const visibleVersions = reviewVersions(draft, review);
    const factReport = factReportPanel(visibleVersions);
    const back = status.acquired ? "Завершить обзор" : "К списку";
    const backToPosts = draft.kind === "own" && can("create_content") ? compose : () => list();
    const panels = [actions(button(back, backToPosts)), info,
      reviewPanel(draft, review, refresh, visibleVersions, Boolean(factReport), canDecide)];
    if (factReport) panels.push(factReport);
    if (preview) {
      const afterApproval = draft.kind === "own" ? async () => { await endReview(); return open(id, false); }
        : () => list({ searchText: "" });
      panels.push(releasePanel(draft, review, preview, refresh, afterApproval, quota.timezone, canDecide));
    }
    if (preview?.approval) {
      panels.push(await deliveryDetails(draft.id, refresh, canDecide && draft.kind === "own", quota.timezone));
      if (current !== generation) return;
    }
    area.replaceChildren(...panels);
    let updating = false;
    timer = setInterval(async () => {
      if (updating || current !== generation || (!status.acquired && document.hidden)) return;
      updating = true;
      try {
        if (status.acquired) {
          const renewed = await claim(workspace);
          if (current === generation && !renewed.acquired) {
            await open(id, false);
            showStatus("Обзор завершён. Черновик открыл другой редактор.");
          }
        } else {
          const presence = (await presenceFor([id])).get(id);
          if (current !== generation) return;
          showReviewPresence(badge, presence, false);
          if (take) take.disabled = Boolean(presence);
        }
      } catch {
        // Repeat on the next interval. The server checks access before saving.
      } finally {
        updating = false;
      }
    }, status.acquired ? 30_000 : 5_000);
  }

  async function compose() {
    const current = ++generation;
    clearInterval(timer);
    await endReview();
    if (current !== generation) return;
    const editor = textForm(null, "Сохранить черновик", async (data, _node, key) => {
      const draft = await api("/content", "POST", data, { "Idempotency-Key": key });
      if (current === generation) await open(draft.id);
    });
    area.replaceChildren(tabs("own"), editor);
  }

  function tabs(active) {
    const nav = element("nav", undefined, { className: "editorial-tabs" });
    nav.setAttribute("aria-label", "Разделы постов");
    const entries = [
      ...Object.entries(sourceGroups).map(([group, title]) => [group, title, () => list({ group })]),
      ["feed", "Лента", () => feed()],
      ["expired", "Скисшие посты", () => expired()],
    ];
    if (can("create_content")) entries.push(["own", "Написать свой пост", compose]);
    for (const [key, title, go] of entries) {
      const tab = button(title, go);
      tab.setAttribute("aria-pressed", String(key === active));
      nav.append(tab);
    }
    return nav;
  }

  async function feed(filters = feedFilters, offset = 0) {
    const current = ++generation;
    clearInterval(timer);
    await endReview();
    const params = new URLSearchParams({ limit: PAGE + 1, offset });
    for (const [key, value] of Object.entries(filters)) {
      if (value) params.set(key, value);
    }
    const result = await api(`/content/feed?${params}`);
    if (current !== generation) return;
    feedFilters = filters;
    const platformChoices = {
      "": "Все площадки",
      ...Object.fromEntries(result.platforms.map((item) => [item.id, item.name])),
    };
    const filtersForm = form({ className: "editorial-feed-filters" });
    const start = fieldInput("from_date", filters.from_date, { type: "date" });
    const end = fieldInput("to_date", filters.to_date, { type: "date" });
    filtersForm.append(
      label("Площадка", select("platform_id", platformChoices, filters.platform_id)),
      label("Дата с", start), label("Дата по", end),
      label("Поиск по постам", fieldInput("search", filters.search, { maxLength: 120 })),
      submitButton("Найти"),
    );
    bindForm(filtersForm, (node) => feed(Object.fromEntries(new FormData(node))));

    const cards = result.posts.slice(0, PAGE).map((item) => {
      const row = card(item.title || "Пост без заголовка");
      row.append(copy([item.platform_name, languages[item.language],
        timeText(item.published_at, result.timezone)].join(" · ")));
      const body = element("details");
      body.append(element("summary", "Читать пост"), copy(item.text));
      row.append(body);
      if (item.publication_url) row.append(externalLink(item.publication_url));
      return row;
    });
    area.replaceChildren(tabs("feed"), filtersForm,
      ...(cards.length ? cards : [copy("Публикаций по этим условиям нет.")]),
      counter(result.posts, offset, (next) => feed(filters, next)));
  }

  async function expired(offset = 0) {
    const current = ++generation;
    clearInterval(timer);
    await endReview();
    const items = await api(`/content/expired?limit=${PAGE + 1}&offset=${offset}`);
    if (current !== generation) return;
    const cards = items.slice(0, PAGE).map((item) => {
      const row = card(item.title || "Пост без заголовка");
      if (item.source_name) row.append(copy(item.source_name));
      if (item.source_url) row.append(externalLink(item.source_url));
      row.append(copy(`Срок истёк ${timeText(item.expires_at)}`));
      if (can("approve_publication")) row.append(actions(button("Вернуть в очередь", async () => {
        await api(`/content/${encodeURIComponent(item.id)}/requeue`, "POST",
          { approval_id: item.approval_id });
        await expired(items.length === 1 ? Math.max(0, offset - PAGE) : offset);
        showStatus("Пост возвращён в очередь.");
      })));
      return row;
    });
    area.replaceChildren(tabs("expired"), ...(cards.length ? cards : [copy("Скисших постов нет.")]),
      counter(items, offset, expired));
  }

  async function list({ group = source, searchText = search, draftsOffset = 0, postsOffset = 0, forwardsOffset = 0 } = {}) {
    const current = ++generation;
    clearInterval(timer);
    await endReview();
    if (current !== generation) return;
    const load = (releaseApproved, offset) => api("/content?" + new URLSearchParams({
      source_group: group, release_approved: releaseApproved, limit: PAGE + 1, offset,
      ...(searchText ? { search: searchText } : {}),
    }));
    const canReadForwards = group === "external" && can("manage_publications");
    const forwardPath = "/content/inbox/telegram";
    const [drafts, posts, forwards] = await Promise.all([
      load(false, draftsOffset), load(true, postsOffset),
      canReadForwards && !searchText
        ? api(`${forwardPath}?without_draft=true&limit=${PAGE + 1}&offset=${forwardsOffset}`) : [],
    ]);
    if (current !== generation) return;
    source = group;
    search = searchText;
    const state = { draftsOffset, postsOffset, forwardsOffset };
    const canCreate = can("create_content");
    const forwardForm = canReadForwards && canCreate ? choiceForm("Добавить сообщение Telegram", [
      label("Ссылка на сообщение", fieldInput("url", "", { type: "url", required: true })),
    ], "Взять в работу", async (node) => {
      const item = await api(forwardPath, "POST", { url: field(node, "url") });
      if (item.draft_id) await open(item.draft_id);
      else await list({ group: "external", searchText: "" });
      showStatus("Материал принят.");
    }) : null;
    const searchForm = form({ className: "editorial-search" });
    searchForm.append(label("Поиск по заголовку", fieldInput("search", search, { maxLength: 120 })),
      submitButton("Найти"));
    bindForm(searchForm, (node) => list({ searchText: field(node, "search") }));

    const badges = new Map();
    function postCard(item, approved) {
      const row = card(item.title || (approved ? "Пост без заголовка" : "Черновик без заголовка"));
      const info = [item.source_name || kinds[item.kind], languages[item.language]].join(" · ");
      const badge = element("p", undefined, { className: "editorial-review-badge", hidden: true });
      badge.setAttribute("aria-live", "polite");
      badges.set(item.id, badge);
      row.append(badge, copy(info), actions(button(approved ? "Открыть пост" : "Открыть черновик", () => open(item.id))));
      return row;
    }
    const intake = forwards.slice(0, PAGE).filter((item) => !item.draft_id).map((item) => {
      const row = card(item.source_name || "Пересылка из Telegram");
      row.append(copy(forwardStates[item.status]), copy(timeText(item.published_at)));
      if (item.url) row.append(externalLink(item.url));
      if (canCreate && item.url && item.status !== "expired") row.append(textForm(
        "Написать свой комментарий", "Сохранить и проверить", async (body) => {
          const draft = await api(`${forwardPath}/${encodeURIComponent(item.id)}/draft`, "POST", body);
          await open(draft.id);
        },
      ));
      return row;
    });
    const board = element("div", undefined, { className: "editorial-board" });
    function column(title, id, rows, empty) {
      const panel = element("section", undefined, { className: "editorial-column", id });
      const heading = element("h2", title, { id: `${id}-title` });
      panel.setAttribute("aria-labelledby", heading.id);
      panel.append(heading, ...(rows.length ? rows : [copy(empty)]));
      return panel;
    }
    const draftCards = drafts.slice(0, PAGE).map((item) => postCard(item, false));
    const left = column("Черновики", "post-drafts", draftCards.length ? draftCards : intake, "Черновиков пока нет.");
    left.append(counter(drafts, draftsOffset, (next) => list({ ...state, draftsOffset: next })));
    if (draftCards.length) left.append(...intake);
    if (intake.length || forwardsOffset) {
      left.append(actions(button("Обновить пересылки", () => list(state))),
        counter(forwards, forwardsOffset, (next) => list({ ...state, forwardsOffset: next }), " по пересылкам"));
    }
    const right = column("Согласованные посты", "approved-posts", posts.slice(0, PAGE).map((item) => postCard(item, true)), "Согласованных постов пока нет.");
    right.append(counter(posts, postsOffset, (next) => list({ ...state, postsOffset: next })));
    board.append(left, right);
    area.replaceChildren(tabs(group), ...(forwardForm ? [forwardForm] : []), searchForm, board);
    if (!badges.size) return;
    let updating = false;
    const update = async () => {
      if (updating || document.hidden || current !== generation) return;
      updating = true;
      try {
        const presences = await presenceFor([...badges.keys()]);
        if (current !== generation) return;
        for (const [id, badge] of badges) showReviewPresence(badge, presences.get(id));
      } catch {
        // Retry without replacing the list or taking focus.
      } finally {
        updating = false;
      }
    };
    timer = setInterval(update, 5_000);
    await update();
  }

  const target = new URLSearchParams(location.search).get("post");
  if (target) await open(target);
  else await list();
}

export function mountSourceIntake() {
  const panel = document.querySelector("#source-materials");
  if (!panel) return;
  const area = panel.querySelector(".source-materials-list");
  let generation = 0;

  async function load(view, offset = 0) {
    const current = ++generation;
    const items = await api(`/content/inbox?view=${view}&limit=${PAGE + 1}&offset=${offset}`);
    if (current !== generation) return;
    const cards = items.slice(0, PAGE).map((item) => {
      const row = card(item.source_name);
      row.append(externalLink(item.url));
      if (item.selection_reason) row.append(copy(item.selection_reason));
      if (item.candidate_status === "pending") {
        const decide = async (decision) => {
          await api(`/content/inbox/${encodeURIComponent(item.id)}/decision`, "PUT", { decision });
          await load(view, offset);
        };
        row.append(actions(button("Взять в работу", () => decide("accepted")), button("Отклонить", () => decide("rejected"))));
      } else {
        row.append(textForm("Написать комментарий", "Сохранить и проверить", async (body, _node, key) => {
          const draft = await api("/content/from-source", "POST", { ...body, source_revision_id: item.id },
            { "Idempotency-Key": key });
          window.location.assign(`/manage/posts?post=${encodeURIComponent(draft.id)}`);
        }));
      }
      return row;
    });
    area.replaceChildren(actions(button("Отобранные материалы", () => load("editorial")),
      button("Ручной разбор", () => load("manual"))),
    ...(cards.length ? cards : [copy("Материалов пока нет.")]), counter(items, offset, (next) => load(view, next)));
  }

  panel.addEventListener("toggle", () => {
    if (panel.open && !area.childElementCount) void action(null, () => load("editorial"));
  });
}
