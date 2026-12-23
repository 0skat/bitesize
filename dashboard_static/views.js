// Pages: which one is showing, and the menu that moves between them.
//
// Each page is a hash URL, so reload, back and bookmarks work without the
// server knowing about any of them. The feed's filters are pages too.

const FEED_VIEWS = { "": "all", unread: "unread", saved: "saved", hidden: "hidden" };

async function loadSettingsPage() {
  await loadSettings();
  if (!passwordMode) verifyToken();
}

// `load` runs on the first visit. Settings and Kindle draw from one request.
const PAGES = {
  settings: { title: "Settings", load: loadSettingsPage, key: "settings" },
  kindle: { title: "Kindle", load: loadSettingsPage, key: "settings" },
  sources: { title: "Sources", load: refreshSources, key: "sources" },
  issue: { title: "Issue", load: () => loadIssueList(), key: "issue" },
  preview: { title: "Preview", load: loadPreview, key: "preview" },
};

const loadedPages = new Set();
const pageScroll = {};
let currentPage = "";

function forgetPage(key) {
  loadedPages.delete(key);
}

async function loadPage(name) {
  const { key, load } = PAGES[name];
  if (loadedPages.has(key)) return;
  loadedPages.add(key);
  try {
    await load();
  } catch (e) {
    forgetPage(key);            // the next visit tries again
    setStatus($(`#${name}-status`), e.message, false);
  }
}

function showPage() {
  const route = location.hash.replace(/^#\/?/, "");
  const isPage = Object.hasOwn(PAGES, route);
  const view = Object.hasOwn(FEED_VIEWS, route) ? FEED_VIEWS[route] : "all";
  const name = isPage ? route : "feed";
  const title = isPage ? PAGES[name].title : "BiteSIze";

  if (currentPage) pageScroll[currentPage] = scrollY;
  currentPage = name;
  $$(".panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${name}`));
  $$("#menu a").forEach((a) => {
    if (a.dataset.page === name) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  $("#view-title").textContent = title;
  document.title = isPage ? `${title} · BiteSIze` : title;
  $("#home").hidden = !isPage;
  openMenu(false);

  if (isPage) {
    loadPage(name);
  } else {
    // Back to the feed means the view it was left in, not always All.
    $("#home").href = location.hash || "#/";
    if (!showFeed(view)) pageScroll.feed = 0;
  }
  scrollTo(0, pageScroll[name] || 0);
}

// Pages share one document, so the browser would restore the wrong one's place.
history.scrollRestoration = "manual";
window.addEventListener("hashchange", () => {
  if (!$("#app-shell").hidden) showPage();
});

// ── Menu ────────────────────────────────────────────────────────────────────

function openMenu(open) {
  $("#menu").hidden = !open;
  $("#menu-button").setAttribute("aria-expanded", String(open));
}

$("#menu-button").onclick = () => openMenu($("#menu").hidden);

document.addEventListener("click", (e) => {
  if (!e.target.closest("#menu-button, #menu") || e.target.closest("#menu a")) openMenu(false);
});

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || $("#menu").hidden) return;
  openMenu(false);
  $("#menu-button").focus();
});

// Buttons that do not catch their own errors still have to say what went wrong.
window.addEventListener("unhandledrejection", (e) => {
  const status = $(`#${currentPage || "feed"}-status`);
  if (e.reason?.message) setStatus(status, e.reason.message, false);
});

startDashboard();
