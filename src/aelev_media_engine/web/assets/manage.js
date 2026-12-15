import { mountJournal, mountSystem } from "./inspection.js";
import { action, api, bindForm, platformAccessAnchor } from "./ui.js";
import { mountUsers } from "./users.js";
import { mountProfile } from "./profile.js";
import { mountSources } from "./sources.js";
import { mountPlatforms } from "./platforms.js";
import { mountReports } from "./reports.js";
import { mountTags } from "./tags.js";
import { mountCover, mountEditorial } from "./editorial.js";
import { mountDistribution } from "./distribution.js";
import { mountOverview } from "./overview.js";
import { mountLanguages } from "./languages.js";

const page = document.body.dataset.page;
const login = document.querySelector("#login-form");
const logout = document.querySelector("#logout");

if (login) {
  bindForm(login, async (node) => {
    const fields = new FormData(node);
    await api("/auth/login", "POST", {
      login: String(fields.get("login")).trim(),
      password: fields.get("password"),
    });
    node.reset();
    const platform = node.dataset.destination === "/manage/settings/platforms";
    const target = platform ? platformAccessAnchor() : "";
    window.location.assign(node.dataset.destination + target);
  });
}

if (logout) {
  logout.addEventListener("click", () => action(logout, async () => {
    await api("/auth/logout", "POST");
    window.location.assign("/manage/login");
  }));
}

const pages = {
  overview: mountOverview,
  selection: mountJournal,
  system: mountSystem,
  posts: mountEditorial,
  distribution: mountDistribution,
  users: mountUsers,
  profile: mountProfile,
  "internal-sources": () => mountSources("internal"),
  "external-sources": () => mountSources("external"),
  platforms: mountPlatforms,
  tags: mountTags,
  reports: mountReports,
  languages: mountLanguages,
  cover: mountCover,
};
if (Object.hasOwn(pages, page)) void action(null, pages[page]);
