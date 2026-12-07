import { action, api, button, element, label, languageName, languageOptions, showStatus } from "./ui.js";

const settingsPath = "/content/languages";

function languageCode(value) {
  try {
    const [tag] = Intl.getCanonicalLocales(value);
    return ["und", "zxx"].includes(tag?.split("-")[0]) ? undefined : tag;
  } catch {
    return undefined;
  }
}

export async function mountLanguages() {
  const area = document.querySelector("#language-settings");
  area.textContent = "Загружаем языки…";
  let profile;
  try {
    profile = await api(settingsPath);
  } catch (error) {
    area.replaceChildren(element("p", error.message), button("Повторить", mountLanguages));
    return;
  }
  const names = new Intl.Collator("ru");
  const catalog = new Map([
    ...profile.languages.map((tag) => [tag, languageName(tag)]),
    ...languageOptions().sort(([left], [right]) => names.compare(left, right))
      .map(([name, tag]) => [tag, name]),
  ]);
  const primary = element("select", undefined, { required: true });
  primary.setAttribute("aria-label", "Основной язык");
  const search = element("input", undefined, {
    type: "search", maxLength: 100, placeholder: "Название или код", autocomplete: "off",
  });
  const choices = element("fieldset");
  const list = element("div", undefined, { className: "language-options" });
  choices.append(element("legend", "Рабочие языки"), list);

  const renderChoices = () => {
    const query = search.value.trim().toLocaleLowerCase("ru");
    const matching = Array.from(catalog).filter(([tag, name]) =>
      tag.toLowerCase().includes(query) || name.toLocaleLowerCase("ru").includes(query));
    const custom = query ? languageCode(query) : undefined;
    if (custom && !catalog.has(custom)) matching.push([custom, languageName(custom)]);
    const selected = new Set(profile.languages);
    const rows = matching.map(([tag, name]) => {
      const isPrimary = tag === profile.primary_language;
      const checkbox = element("input", undefined, {
        type: "checkbox", value: tag, checked: selected.has(tag), disabled: isPrimary,
      });
      checkbox.addEventListener("change", () => {
        const next = checkbox.checked ? [...profile.languages, tag]
          : profile.languages.filter((item) => item !== tag);
        void action(null, () => save(next, profile.primary_language, checkbox));
      });
      return label(isPrimary ? `${name} · основной` : name, checkbox);
    });
    list.replaceChildren(...(rows.length ? rows : [element("p", "Языки не найдены.")]));
  };

  const render = () => {
    for (const tag of profile.languages) {
      if (!catalog.has(tag)) catalog.set(tag, languageName(tag));
    }
    primary.replaceChildren(...profile.languages.map((tag) => new Option(languageName(tag), tag)));
    primary.value = profile.primary_language;
    renderChoices();
  };

  async function save(languages, primaryLanguage, control) {
    const hadFocus = document.activeElement === control;
    primary.disabled = true;
    choices.disabled = true;
    showStatus("Сохраняем языки…");
    try {
      profile = await api(settingsPath, "PUT", {
        expected_version: profile.version, primary_language: primaryLanguage, languages,
      });
      showStatus("Языки редакции сохранены.");
    } catch (error) {
      if (error.status !== 409) throw error;
      profile = await api(settingsPath);
      throw new Error("Настройки изменились. Проверьте список и повторите выбор.");
    } finally {
      const restoreFocus = hadFocus
        && [document.body, control].includes(document.activeElement);
      const scroll = list.scrollTop;
      render();
      primary.disabled = false;
      choices.disabled = false;
      list.scrollTop = scroll;
      if (restoreFocus) {
        const target = control === primary ? primary
          : list.querySelector(`input[value="${CSS.escape(control.value)}"]`);
        target?.focus({ preventScroll: true });
      }
    }
  }

  primary.addEventListener("change", () =>
    void action(null, () => save(profile.languages, primary.value, primary)));
  search.addEventListener("input", () => {
    renderChoices();
    list.scrollTop = 0;
  });
  render();
  area.replaceChildren(label("Основной язык", primary), label("Поиск языка", search), choices);
}
