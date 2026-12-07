import {
  api, bindForm, button, element, form, label, languageName, languageOptions, showStatus,
  submitButton,
} from "./ui.js";

export async function mountLanguages() {
  const area = document.querySelector("#language-settings");
  area.textContent = "Загружаем языки…";
  let profile;
  try {
    profile = await api("/content/languages");
  } catch (error) {
    area.replaceChildren(element("p", error.message), button("Повторить", mountLanguages));
    return;
  }
  const choices = new Map(languageOptions().map(([name, code]) => [
    `${name} (${code})`, code,
  ]));
  const input = element("input", undefined, { maxLength: 100, placeholder: "Например, французский" });
  input.setAttribute("list", "editorial-language-options");
  const suggestions = element("datalist", undefined, { id: "editorial-language-options" });
  for (const name of choices.keys()) suggestions.append(new Option(name, name));
  const selected = new Set(profile.languages);
  const primary = element("select", undefined, { required: true });
  primary.setAttribute("aria-label", "Основной язык");
  const listing = element("div", undefined, { className: "stack" });
  const config = form();
  const update = () => {
    const current = primary.value || profile.primary_language;
    primary.replaceChildren(...Array.from(selected, (tag) => new Option(languageName(tag), tag)));
    primary.value = selected.has(current) ? current : selected.values().next().value;
    listing.replaceChildren(...Array.from(selected, (tag) => {
      const row = element("div", undefined, { className: "editorial-actions" });
      row.append(element("span", languageName(tag)));
      if (tag !== primary.value) row.append(button(`Убрать ${languageName(tag)}`, () => {
        selected.delete(tag);
        update();
      }));
      return row;
    }));
  };
  primary.addEventListener("change", update);
  const add = button("Добавить язык", () => {
    const value = input.value.trim();
    const match = Array.from(choices).find(([name, code]) => name.toLowerCase() === value.toLowerCase()
      || languageName(code).toLowerCase() === value.toLowerCase());
    let tag = match?.[1];
    if (!tag) {
      try { [tag] = Intl.getCanonicalLocales(value); }
      catch { throw new Error("Выберите язык из списка или введите его код."); }
    }
    if (!tag) throw new Error("Выберите язык из списка.");
    selected.add(tag);
    input.value = "";
    update();
  });
  config.append(label("Основной язык", primary), listing, label("Новый язык", input),
    suggestions, add, submitButton("Сохранить языки"));
  bindForm(config, async () => {
    await api("/content/languages", "PUT", { expected_version: profile.version,
      primary_language: primary.value, languages: Array.from(selected) });
    await mountLanguages();
    showStatus("Языки редакции сохранены.");
  });
  update();
  area.replaceChildren(config);
}
