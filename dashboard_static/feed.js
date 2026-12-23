// Feed: every stored story in one scrolling list, newest day first.
//
// Headlines, snippets and image links come from other sites, so they are only
// ever set through textContent and checked URLs.

let feedView = "all";
let feedLoadedView = "";       // what the list shows now, "" before the first load
let feedFirstRun = false;     // nothing has ever been fetched
let feedSection = "";
let feedCursor = "";
let feedToday = "";
let feedRequest = 0;          // a slow page must not land in another view
let feedLoading = false;
let currentId = null;         // the card the keyboard acts on
const feedStories = new Map();
const feedUndo = [];          // {id, from, to}, newest last
let toastTimer = null;

function feedStory(id) {
  return feedStories.get(id);
}

function feedCard(id) {
  return $(`#feed-list [data-id="${id}"]`);
}

function feedError(e) {
  setStatus($("#feed-status"), e.message, false);
}

// How long ago, while that is the useful answer, then the date. Pools from
// before dates were stored only have a time of day.
function publishedLabel(story) {
  if (!story.published_ts) return story.published || "";
  const minutes = Math.floor((Date.now() / 1000 - story.published_ts) / 60);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  if (minutes < 24 * 60) return `${Math.floor(minutes / 60)}h ago`;
  if (minutes < 7 * 24 * 60) return `${Math.floor(minutes / (24 * 60))}d ago`;
  return new Date(story.published_ts * 1000).toLocaleDateString(undefined, {
    year: "numeric", month: "short", day: "numeric",
  });
}

// Days arrive as YYYY-MM-DD. Read as UTC and shown as UTC, they cannot slip.
function dayLabel(day) {
  const age = Math.round((Date.parse(feedToday) - Date.parse(day)) / 86400000);
  if (age === 0) return "Today";
  if (age === 1) return "Yesterday";
  return new Date(day).toLocaleDateString(undefined, {
    timeZone: "UTC", weekday: "long", month: "long", day: "numeric",
  });
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function showSaved(button, saved) {
  button.textContent = saved ? "Saved ✓" : "Save";
  button.setAttribute("aria-pressed", String(saved));
}

function storyImage(story) {
  const url = webUrl(story.image_url);
  if (!url) return null;
  const img = document.createElement("img");
  img.alt = "";
  img.loading = "lazy";
  img.referrerPolicy = "no-referrer";
  img.onerror = () => img.remove();
  img.src = url;
  return img;
}

function storyCard(story) {
  const card = el("article", "story" + (story.read ? " read" : ""));
  card.dataset.id = story.id;

  const text = el("div", "story-text");
  text.append(el("p", "story-meta",
    [story.source, story.section, publishedLabel(story), story.in_book && "In a book"]
      .filter(Boolean).join(" · ")));
  const h = el("h3");
  const open = el("button", "story-link", story.title);
  open.type = "button";
  h.append(open);
  text.append(h, el("p", "story-snippet", story.snippet));
  card.append(text);

  const img = storyImage(story);
  if (img) card.append(img);

  const actions = el("div", "story-actions");
  const save = el("button", "save-btn");
  save.type = "button";
  showSaved(save, story.pick === "keep");
  save.onclick = () => toggleSaved(story.id);
  const hide = el("button", "hide-btn", story.pick === "skip" ? "Unhide" : "Hide");
  hide.type = "button";
  hide.onclick = () => toggleHidden(story.id);
  actions.append(save, hide);
  card.append(actions);

  // Anywhere on the card opens it, except the buttons and selected text.
  card.onclick = (e) => {
    if (e.target.closest(".story-actions") || String(getSelection())) return;
    currentId = story.id;
    openReader(story);
  };
  return card;
}

// ── Loading ─────────────────────────────────────────────────────────────────

function renderSections(sections) {
  const picker = $("#feed-section");
  const options = [new Option("All sections", "")];
  for (const s of sections) options.push(new Option(`${s.name} (${s.count})`, s.name));
  if (feedSection && !sections.some((s) => s.name === feedSection)) {
    options.push(new Option(`${feedSection} (0)`, feedSection));
  }
  picker.replaceChildren(...options);
  picker.value = feedSection;
}

function emptyMessage() {
  if (feedSection) return `Nothing in ${feedSection} here.`;
  if (feedView === "saved") return "Nothing saved yet. Save a story to keep it here.";
  if (feedView === "hidden") return "Nothing hidden.";
  if (feedView === "unread") return "You are all caught up.";
  return "You have hidden everything. Press Get new stories for more.";
}

function welcome() {
  const box = el("div", "feed-empty");
  const get = el("button", "primary", "Get stories now");
  get.type = "button";
  get.onclick = refreshFeed;
  const sources = el("a", "", "Choose your sources");
  sources.href = "#/sources";
  const links = el("p");
  links.append(get, sources);
  box.append(
    el("h2", "", "No stories yet"),
    el("p", "", "New stories arrive every morning if the daily run is installed. You can also get some now."),
    links,
  );
  return box;
}

// Day headings follow their stories: a day with nothing left showing goes too.
function tidyFeed() {
  let heading = null;
  let showing = 0;
  let total = 0;
  const settle = () => { if (heading) heading.hidden = !showing; };
  for (const node of $("#feed-list").children) {
    if (node.classList.contains("feed-day")) {
      settle();
      heading = node;
      showing = 0;
    } else if (node.classList.contains("story") && !node.hidden) {
      showing++;
      total++;
    }
  }
  settle();
  $("#feed-list .feed-empty")?.remove();
  if (total || feedCursor) return;
  $("#feed-list").append(feedFirstRun ? welcome() : el("p", "feed-empty", emptyMessage()));
}

async function loadFeed({ more = false } = {}) {
  if (more && (feedLoading || !feedCursor)) return;
  const request = ++feedRequest;
  feedLoading = true;
  if (!feedLoadedView) $("#feed-list").replaceChildren(el("p", "feed-empty", "Loading stories…"));
  try {
    const query = new URLSearchParams({
      view: feedView, section: feedSection, cursor: more ? feedCursor : "",
    });
    const page = await api(`/api/feed?${query}`);
    if (request !== feedRequest) return;

    const list = $("#feed-list");
    if (!more) {
      list.replaceChildren();
      feedStories.clear();
      currentId = null;
    }
    feedLoadedView = feedView;
    feedFirstRun = page.first_run;
    feedToday = page.today;
    feedCursor = page.next_cursor;
    let day = [...list.querySelectorAll(".feed-day")].pop()?.dataset.day;
    for (const story of page.stories) {
      if (story.day !== day) {
        day = story.day;
        const heading = el("h2", "feed-day", dayLabel(day));
        heading.dataset.day = day;
        list.append(heading);
      }
      feedStories.set(story.id, story);
      list.append(storyCard(story));
    }
    renderSections(page.sections);
    tidyFeed();
    if (!more) setStatus($("#feed-status"), "", true);
  } catch (e) {
    if (request !== feedRequest) return;
    feedError(e);
    if (!feedLoadedView) $("#feed-list").replaceChildren();
    return;
  } finally {
    if (request === feedRequest) feedLoading = false;
  }
  const button = $("#feed-more");
  button.hidden = !feedCursor;
  // Observing again reports the button's position afresh, so a page too short
  // to push it off screen loads the next one.
  feedObserver.unobserve(button);
  if (feedCursor) feedObserver.observe(button);
}

const feedObserver = new IntersectionObserver(
  (entries) => { if (entries.some((e) => e.isIntersecting)) loadFeed({ more: true }); },
  { rootMargin: "600px" },
);
$("#feed-more").onclick = () => loadFeed({ more: true });

// ── Save, hide, undo ────────────────────────────────────────────────────────

function belongsInView(story) {
  if (feedView === "saved") return story.pick === "keep";
  if (feedView === "hidden") return story.pick === "skip";
  return story.pick !== "skip";
}

async function putState(id, pick) {
  await api(`/api/feed/${id}`, { method: "PUT", body: JSON.stringify({ pick }) });
  const story = feedStory(id);
  const card = feedCard(id);
  if (!story || !card) return false;
  story.pick = pick;
  // Hidden in place rather than removed, so undo puts it back where it was.
  card.hidden = !belongsInView(story);
  showSaved(card.querySelector(".save-btn"), pick === "keep");
  card.querySelector(".hide-btn").textContent = pick === "skip" ? "Unhide" : "Hide";
  if (readerIsOpen()) showSaved($("#reader-save"), pick === "keep");
  tidyFeed();
  return true;
}

function toast(message) {
  $("#feed-toast-text").textContent = message;
  $("#feed-toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("#feed-toast").hidden = true; }, 6000);
}

async function changeState(id, to) {
  const from = feedStory(id)?.pick;
  if (!from || from === to) return;
  try {
    await putState(id, to);
    feedUndo.push({ id, from, to });
    toast(to === "keep" ? "Saved." : to === "skip" ? "Hidden."
      : from === "keep" ? "Removed from saved." : "Back in the feed.");
    setStatus($("#feed-status"), "", true);
    if ($("#book").open) loadBook().catch(feedError);
  } catch (e) {
    feedError(e);
    if (readerIsOpen()) readerNote(e.message);
  }
}

function toggleSaved(id) {
  return changeState(id, feedStory(id)?.pick === "keep" ? "undecided" : "keep");
}

function toggleHidden(id) {
  return changeState(id, feedStory(id)?.pick === "skip" ? "undecided" : "skip");
}

async function undoState() {
  const last = feedUndo.pop();
  if (!last) return;
  try {
    // The story may have been left behind in another view or section.
    if (!(await putState(last.id, last.from))) await loadFeed();
    $("#feed-toast").hidden = true;
  } catch (e) {
    feedUndo.push(last);
    feedError(e);
  }
}
$("#feed-undo").onclick = undoState;

// Called by the reader once an article has come back.
function storyWasRead(id) {
  const story = feedStory(id);
  if (story) story.read = true;
  feedCard(id)?.classList.add("read");
}

// ── Keyboard ────────────────────────────────────────────────────────────────

function visibleCards() {
  return [...$$("#feed-list .story")].filter((c) => !c.hidden);
}

function setCurrent(card) {
  $("#feed-list .story.current")?.classList.remove("current");
  if (!card) return;
  currentId = Number(card.dataset.id);
  card.classList.add("current");
  card.querySelector(".story-link").focus({ preventScroll: true });
  card.scrollIntoView({ block: "nearest" });
}

// The marked card, or the first one on screen when nothing is marked yet.
function currentCard() {
  const marked = currentId && feedCard(currentId);
  if (marked && !marked.hidden) return marked;
  return visibleCards().find((c) => c.getBoundingClientRect().bottom > 80);
}

function stepCurrent(by) {
  const cards = visibleCards();
  const at = cards.indexOf(feedCard(currentId));
  setCurrent(at < 0 ? currentCard() : cards[at + by] || cards[at]);
}

async function decideCurrent(to) {
  const card = currentCard();
  if (!card) return;
  const cards = visibleCards();
  const next = cards[cards.indexOf(card) + 1];
  await changeState(Number(card.dataset.id), to);
  setCurrent(next || (card.hidden ? visibleCards().pop() : card));
}

document.addEventListener("keydown", (e) => {
  if (!$("#panel-feed").classList.contains("active") || $("#app-shell").hidden) return;
  if ($("dialog[open]") || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.target.closest("input, textarea, select")) return;
  const action = {
    ArrowRight: () => decideCurrent("keep"),
    ArrowLeft: () => decideCurrent("skip"),
    j: () => stepCurrent(1),
    k: () => stepCurrent(-1),
    z: undoState,
  }[e.key.length === 1 ? e.key.toLowerCase() : e.key];
  if (!action || e.repeat) return;
  e.preventDefault();
  action();
});

// ── Toolbar ─────────────────────────────────────────────────────────────────

// Called on every visit to the feed. Coming back from another page keeps the
// list and its place; only a different view loads again.
function showFeed(view) {
  const same = view === feedView && view === feedLoadedView;
  feedView = view;
  $$("#feed-views button").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.view === view)));
  if (!same) loadFeed();
  return same;
}

$$("#feed-views button").forEach((button) => {
  button.onclick = () => {
    location.hash = button.dataset.view === "all" ? "#/" : `#/${button.dataset.view}`;
  };
});

$("#feed-section").onchange = (e) => {
  feedSection = e.target.value;
  loadFeed();
};

async function refreshFeed() {
  const button = $("#feed-refresh");
  if (button.disabled) return;
  const status = $("#feed-status");
  button.disabled = true;
  try {
    setStatus(status, "Getting new stories… this takes about a minute.", true);
    const res = await api("/api/pools/refresh", { method: "POST" });
    await loadFeed();
    setStatus(status, `Checked every source: ${res.pool.stored} stories.`, true);
  } catch (e) {
    feedError(e);
  } finally {
    button.disabled = false;
  }
}
$("#feed-refresh").onclick = refreshFeed;

// ── Book ────────────────────────────────────────────────────────────────────

async function loadBook() {
  const { waiting, published } = await api("/api/book");
  const again = $("#book-again");
  $("#book-count").textContent = waiting === 0
    ? "No new saved stories."
    : `${waiting} saved ${waiting === 1 ? "story" : "stories"} for the next book.`;
  $("#book-again-row").hidden = !published;
  $("#book-again-text").textContent = `Also repeat ${published} already in a book`;
  if (!published) again.checked = false;
  const ready = () => { $("#book-build").disabled = !waiting && !again.checked; };
  again.onchange = ready;
  ready();
}

$("#book").addEventListener("toggle", () => {
  if ($("#book").open) loadBook().catch(feedError);
});

function builtMessage(res) {
  const parts = [`Built a book with ${res.stories} ${res.stories === 1 ? "story" : "stories"}.`];
  if (res.previews) parts.push(`${res.previews} only as a preview.`);
  if (res.left_out.length) parts.push(`Left out, still saved: ${res.left_out.join("; ")}.`);
  parts.push("Find it under Menu, Issue.");
  return parts.join(" ");
}

$("#book-build").onclick = async () => {
  const status = $("#feed-status");
  const button = $("#book-build");
  button.disabled = true;
  try {
    setStatus(status, "Building the book… this can take a few minutes.", true);
    const res = await api("/api/book/build", {
      method: "POST",
      body: JSON.stringify({ include_published: $("#book-again").checked }),
    });
    forgetPage("issue");
    $("#book-again").checked = false;
    await loadBook();
    await loadFeed();
    setStatus(status, builtMessage(res), true);
  } catch (e) {
    feedError(e);
    button.disabled = false;
  }
};
