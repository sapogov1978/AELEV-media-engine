import { api, button, element } from "./ui.js";

const PAGE = 12;
const recordPlural = new Intl.PluralRules("ru");

function pagination(title, page, last, total, go, bottom = false) {
  const nav = element("nav", undefined, { className: "post-pagination" });
  nav.setAttribute("aria-label", bottom ? title + " · внизу" : title);
  const unit = { one: "запись", few: "записи", many: "записей" }[recordPlural.select(total)];
  const count = total ? `Страница ${page} из ${last} · ${total} ${unit}` : "0 записей";
  const status = element("span", count, { className: "page-count" });
  if (!bottom && total) status.setAttribute("role", "status");
  const numbers = element("div", undefined, { className: "post-page-numbers" });

  function control(text, number) {
    const node = button(text, () => go(number));
    node.disabled = number < 1 || number > last || number === page;
    if (number === page) node.setAttribute("aria-current", "page");
    return node;
  }

  const start = last <= 7 ? 2 : Math.max(2, Math.min(page - 1, last - 3));
  const end = last <= 7 ? last - 1 : start + 2;
  numbers.append(control("1", 1));
  if (start > 2) numbers.append("…");
  for (let number = start; number <= end; number++) numbers.append(control(String(number), number));
  if (end < last - 1) numbers.append("…");
  if (last > 1) numbers.append(control(String(last), last));
  nav.append(status, control("Назад", page - 1), numbers, control("Вперёд", page + 1));
  return nav;
}

function draw(root, title, page, last, total, rows, empty, go, focus) {
  root.setAttribute("aria-label", `${title}, страница ${page} из ${last}`);
  root.setAttribute("role", "group");
  root.replaceChildren(pagination(title, page, last, total, go), ...rows);
  if (!total && empty) root.append(element("p", empty, { className: "empty" }));
  if (last > 1) root.append(pagination(title, page, last, total, go, true));
  if (focus) {
    root.focus({ preventScroll: true });
    root.scrollIntoView({ block: "start" });
  }
}

// Списки, для которых API возвращает весь набор сразу.
export function localList({ title, empty, render = (rows) => rows }) {
  const root = element("div", undefined, { className: "entity-list", tabIndex: -1 });
  let items = [];
  let page = 1;
  function show(data, number = page, focus = false) {
    items = data;
    const last = Math.max(1, Math.ceil(items.length / PAGE));
    page = Math.max(1, Math.min(number, last));
    const start = (page - 1) * PAGE;
    const rows = items.length ? render(items.slice(start, start + PAGE)) : [];
    draw(root, title, page, last, items.length, rows, empty, (next) => show(items, next, true), focus);
  }
  function reveal(index) {
    const number = Math.floor(index / PAGE) + 1;
    if (index >= 0 && number !== page) show(items, number);
  }
  return { root, show, reveal };
}

// Все флажки остаются в форме для FormData и переключателя «Все».
export function pageChoices(group, title, choices) {
  if (choices.length <= PAGE) {
    group.append(...choices);
    return;
  }
  const list = localList({
    title, render: (visible) => {
      for (const item of choices) item.hidden = !visible.includes(item);
      return choices;
    },
  });
  list.root.classList.add("paged-choices");
  list.show(choices);
  group.append(list.root);
}

// Для больших списков сервер выдаёт одну страницу и общее число записей.
export function pageList({ title, path, key = path, pages = new Map(), params = {}, render, empty,
  active = () => true, onPage }) {
  const root = element("div", undefined, { className: "post-list", tabIndex: -1 });
  let request = 0;

  async function load(number, focus = false) {
    const current = ++request;
    const query = new URLSearchParams(typeof params === "function" ? params() : params).toString();
    const saved = pages.get(key);
    const page = number ?? (saved?.query === query ? saved.page : 1);
    const args = new URLSearchParams(query);
    args.set("limit", PAGE);
    args.set("offset", (page - 1) * PAGE);
    args.set("include_total", "true");
    const { result, total } = await api(`${path}?${args}`, "GET", undefined, {}, { withTotal: true });
    if (current !== request || !active()) return;
    const last = Math.max(1, Math.ceil(total / PAGE));
    // После удаления или перемещения записи последняя страница может исчезнуть.
    if (page > last && total) return load(last, focus);
    const selected = Math.min(page, last);
    const rows = render(result);
    pages.set(key, { page: selected, query });
    draw(root, title, selected, last, total, rows, empty, (next) => load(next, true), focus);
    if (focus) onPage?.();
  }
  return { root, load };
}
