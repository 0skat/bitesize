// Reader: one story, full screen, over whatever list it was opened from.
//
// The list underneath is never touched, so closing puts you back exactly where
// you were. Opening adds a history entry, so the phone's back gesture closes
// the reader instead of leaving the app.
//
// Article text comes from other people's websites. It only ever reaches the
// page through textContent, never as HTML.

const reader = $("#reader");
let readerRequest = 0;    // a slow response must not land in the next story

function readerIsOpen() {
  return reader.open;
}

// Feeds supply these URLs, and `javascript:` would run in the dashboard.
function webUrl(url) {
  return /^https?:\/\//i.test((url || "").trim()) ? url.trim() : "";
}

function readerParagraphs(text, title) {
  const parts = (text || "").split(/\n+/).map((p) => p.trim()).filter(Boolean);
  // Extracted pages often start by repeating the headline.
  if (parts.length > 1 && parts[0].toLowerCase() === (title || "").trim().toLowerCase()) {
    parts.shift();
  }
  return parts;
}

function renderReaderBody(text, title) {
  $("#reader-body").replaceChildren(
    ...readerParagraphs(text, title).map((part) => {
      const p = document.createElement("p");
      p.textContent = part;
      return p;
    }),
  );
}

function readerNote(message, { retry = false, busy = false } = {}) {
  $("#reader-note").hidden = !message;
  $("#reader-note-text").textContent = message;
  $("#reader-retry").hidden = !retry;
  reader.classList.toggle("loading", busy);
  $("#reader-body").setAttribute("aria-busy", String(busy));
}

function renderReaderHead(story) {
  $("#reader-meta").textContent =
    [story.section, story.source, publishedLabel(story)].filter(Boolean).join(" · ");
  $("#reader-title").textContent = story.title;
  const link = $("#reader-original");
  const url = webUrl(story.url);
  link.hidden = !url;
  if (url) link.href = url;
  else link.removeAttribute("href");
}

// `reason` comes from page_check.py.
function whyNotFull(article) {
  const code = article.http_status ? ` (error ${article.http_status})` : "";
  return {
    refused: `The site refused to send the article${article.http_status >= 400 ? code : ""}.`,
    paywalled: "The site asks for a subscription.",
    missing: `The page is no longer there${code}.`,
    server: `The site is having problems${code}.`,
    timeout: "The site is taking too long to answer.",
    unreachable: "The site could not be reached.",
    no_text: "No article text could be found on the page.",
  }[article.reason] || "The full article could not be loaded.";
}

function readerMessage(article) {
  if (article.status === "full") {
    return article.fetched_via === "direct" ? "" : `Full article, from ${article.fetched_via}.`;
  }
  const why = whyNotFull(article);
  if (article.fetched_via === "brave") return `Excerpt from Brave Search. ${why}`;
  return article.status === "preview" ? `Preview only. ${why}` : why;
}

async function loadStory(story, retry = false) {
  const request = ++readerRequest;
  renderReaderBody("", "");
  readerNote("Loading the full article…", { busy: true });
  try {
    const article = await api(`/api/pools/articles/${story.id}/open`, {
      method: "POST",
      body: JSON.stringify({ retry }),
    });
    if (request !== readerRequest) return;
    renderReaderBody(article.content, article.title);
    readerNote(readerMessage(article), { retry: article.status !== "full" });
    storyWasRead(story.id);
  } catch (e) {
    if (request !== readerRequest) return;
    renderReaderBody(story.snippet, story.title);
    readerNote(story.snippet ? `Preview only. ${e.message}` : e.message, { retry: true });
  }
}

function showStory(story) {
  renderReaderHead(story);
  $("#reader-retry").onclick = () => loadStory(story, true);
  showSaved($("#reader-save"), feedStory(story.id)?.pick === "keep");
  $("#reader-save").onclick = () => toggleSaved(story.id);
  if (!reader.open) reader.showModal();
  reader.scrollTop = 0;
  loadStory(story);
}

function openReader(card) {
  const { id, title, url, source, section, published, published_ts, snippet } = card;
  const story = { id, title, url, source, section, published, published_ts, snippet };
  history.pushState({ story }, "");
  showStory(story);
}

// Close button, Escape and the back button all end up here exactly once: the
// first two leave our history entry behind, going back has already used it.
reader.addEventListener("close", () => {
  readerRequest++;
  if (history.state?.story) history.back();
});

$("#reader-close").onclick = () => reader.close();

window.addEventListener("popstate", (e) => {
  if (e.state?.story) showStory(e.state.story);
  else reader.close();
});

// A reload starts on the list, so drop an entry left over from before it.
if (history.state?.story) history.replaceState(null, "");
