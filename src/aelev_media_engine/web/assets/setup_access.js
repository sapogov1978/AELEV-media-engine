const storageKey = "installation-code";

function removeFragment() {
  if (window.location.hash) {
    history.replaceState(history.state, "", window.location.pathname + window.location.search);
  }
}

export function clearSetupAccess() {
  try { sessionStorage.removeItem(storageKey); } catch { /* Хранилище может быть отключено. */ }
  removeFragment();
}

export async function setupAccess(checkPath) {
  window.addEventListener("hashchange", () => {
    if (window.location.hash) window.location.reload();
  });
  const fragment = window.location.hash.slice(1);
  removeFragment();
  let key = fragment;
  try { key ||= sessionStorage.getItem(storageKey); } catch { /* Доступ передаёт внешний мастер. */ }
  if (key && /^[A-Za-z0-9_-]{43}$/.test(key)) {
    try {
      const response = await fetch(checkPath, {
        method: "POST",
        headers: { "X-Setup-Code": key },
        cache: "no-store",
      });
      if (response.ok) {
        try { sessionStorage.setItem(storageKey, key); } catch { /* Достаточно текущей вкладки. */ }
        return key;
      }
    } catch {
      // После ошибки связи пользователь может снова открыть мастер из архива.
    }
  }
  clearSetupAccess();
  document.querySelector("#setup-launch-help").hidden = false;
  return null;
}
