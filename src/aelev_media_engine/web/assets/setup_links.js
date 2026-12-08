export function updatePanelLink(input, link) {
  let url;
  try { url = new URL(input.value); } catch { /* Wait for a complete address. */ }
  const valid = url && ["http:", "https:"].includes(url.protocol) && !url.username && !url.password
    && !/[\\\s]/.test(input.value);
  input.setCustomValidity(!input.value || valid ? "" : "Укажите ссылку HTTP или HTTPS.");
  link.hidden = !valid;
  if (valid) link.href = url.href;
  else link.removeAttribute("href");
}
