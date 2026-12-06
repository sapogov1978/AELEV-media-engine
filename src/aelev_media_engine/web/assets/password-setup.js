const parameters = new URLSearchParams(window.location.hash.slice(1));
const login = parameters.get("login") || "";
const code = parameters.get("code") || "";

if (/^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$/.test(login) && /^[A-Za-z0-9_-]{43}$/.test(code)) {
  const fields = document.querySelector("#password-setup").elements;
  for (const [name, value] of [["login", login], ["setup_code", code]]) {
    const field = fields.namedItem(name);
    field.value = value;
    field.closest("label").hidden = true;
  }
  window.history.replaceState(null, "", window.location.pathname);
}
