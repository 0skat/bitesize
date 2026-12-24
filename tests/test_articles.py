"""Opening a story: fetch its page once, keep it, and say what it is."""

import json
import gzip
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import articles
import auth
import config
import dashboard
import feed
import paywall
import pool as pool_store
import settings_store as store
from settings_store import _get_connection

LONG = "A full paragraph of the article. " * 40
AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture
def story(isolated_store):
    pid = pool_store.record_pool([{
        "title": "Story", "url": "https://news.test/a", "source": "News",
        "category": "Tech", "content": "What the feed said.",
    }])
    return pool_store.load_pool(pid)["articles"][0]["id"]


@pytest.fixture
def page(monkeypatch):
    """Replace the network. `page.text` is what every fetch finds."""
    class Page:
        text, calls = LONG, 0

    def fetch(url, **kw):
        Page.calls += 1
        return Page.text, "direct" if Page.text else None

    monkeypatch.setattr(paywall, "fetch_best", fetch)
    return Page


@pytest.fixture
def client(isolated_store, tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "DASHBOARD_TOKEN", "test-token")
    monkeypatch.setattr(auth, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(auth, "SECRET_FILE", tmp_path / "secret")
    return dashboard.app.test_client()


def _age(days):
    with _get_connection() as conn:
        conn.execute(
            "UPDATE article_texts SET fetched_at = strftime('%Y-%m-%dT%H:%M:%S',"
            " 'now', ?)", (f"-{days} days",))


# ── Status ──────────────────────────────────────────────────────────────────


def test_full_article_is_fetched_once_then_served_from_the_database(story, page):
    first = articles.open_article(story)
    assert (first["status"], first["content"], first["fetched_via"]) == (
        "full", LONG, "direct")
    again = articles.open_article(story, retry=True)
    assert again["content"] == LONG
    assert page.calls == 1


def test_blocked_page_shows_the_snippet_as_a_preview(story, page):
    page.text = ""
    got = articles.open_article(story)
    assert (got["status"], got["content"], got["fetched_via"]) == (
        "preview", "What the feed said.", "snippet")


def test_a_teaser_is_a_preview_even_past_min_body_chars(story, page):
    page.text = "Subscribe to keep reading this. " * 10
    assert 180 < len(page.text) < articles.FULL_MIN_CHARS
    got = articles.open_article(story)
    assert (got["status"], got["content"]) == ("preview", page.text)


def test_nothing_at_all_is_failed(isolated_store, page):
    page.text = ""
    pid = pool_store.record_pool([{"title": "x", "url": "https://news.test/x"}])
    got = articles.open_article(pool_store.load_pool(pid)["articles"][0]["id"])
    assert (got["status"], got["content"]) == ("failed", "")


@pytest.mark.parametrize("url", ["", "file:///etc/passwd", "javascript:alert(1)"])
def test_only_web_urls_are_fetched(isolated_store, page, url):
    pid = pool_store.record_pool([{"title": "x", "url": url, "content": "s"}])
    got = articles.open_article(pool_store.load_pool(pid)["articles"][0]["id"])
    assert got["status"] == "preview"
    assert page.calls == 0


def test_failure_is_remembered_until_a_retry(story, page):
    page.text = ""
    articles.open_article(story)
    page.text = LONG
    assert articles.open_article(story)["status"] == "preview"
    assert page.calls == 1
    assert articles.open_article(story, retry=True)["status"] == "full"


# ── Short but whole, and live blogs ─────────────────────────────────────────

BRIEF = ("Grain futures were higher in early trading on Thursday. Corn was up one cent at"
         " four dollars a bushel. Wheat rose by two cents. Beef was higher and pork was lower"
         " on the exchange, traders said, ahead of the long holiday weekend.")


def _page(body, **data):
    data = {"@type": "NewsArticle", "isAccessibleForFree": True, **data}
    return (f"<html><head><script type='application/ld+json'>{json.dumps(data)}</script></head>"
            f"<body><article><h1>News</h1><p>{body}</p></article></body></html>").encode()


@pytest.fixture
def web(monkeypatch):
    """Serve these bytes instead of the network. The extraction is the real one."""
    def serve(raw):
        monkeypatch.setattr("feed._download_within", lambda url, seconds, report=None: raw)
    return serve


@pytest.mark.parametrize("data,status", [
    ({"articleBody": BRIEF}, "full"),
    ({"articleBody": BRIEF, "isAccessibleForFree": False}, "preview"),
    ({"articleBody": BRIEF, "isAccessibleForFree": None}, "preview"),
    ({"articleBody": BRIEF + "..."}, "preview"),
    ({}, "preview"),
])
def test_a_short_article_is_full_only_on_the_publishers_word(story, web, data, status):
    web(_page(BRIEF, **data))
    got = articles.open_article(story)
    assert got["status"] == status
    assert "Corn was up" in got["content"]


def test_the_publishers_own_longer_text_is_used(story, web):
    web(_page(BRIEF, articleBody=BRIEF + " And there is much more to say."))
    got = articles.open_article(story)
    assert (got["status"], got["content"][-24:]) == ("full", "ere is much more to say.")


def _live(**data):
    return _page("Follow the latest transfer news here as it happens through the day.", **{
        "@type": "LiveBlogPosting",
        "liveBlogUpdate": [
            {"@type": "BlogPosting", "headline": f"Entry {n}", "articleBody": f"<b>{BRIEF}</b>"}
            for n in range(4)], **data})


def test_a_live_blog_is_read_with_its_entries(story, web):
    web(_live())
    got = articles.open_article(story)
    assert got["status"] == "full"
    assert "Follow the latest" in got["content"]
    assert "Entry 3\nGrain futures" in got["content"]


def test_a_paid_live_blog_is_left_alone(story, web):
    web(_live(isAccessibleForFree=False))
    got = articles.open_article(story)
    assert (got["status"], got["reason"]) == ("preview", "paywalled")
    assert "Entry" not in got["content"]


# ── Brave's excerpt when the page refuses ───────────────────────────────────


@pytest.fixture
def brave(isolated_store, monkeypatch):
    """Turn the fallback on, with a fake Brave. `brave.text` is what it holds."""
    store.init_db()
    store.update_settings({"brave_context_enabled": True, "brave_api_key": "k"})
    monkeypatch.setattr(config, "_settings", None)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.setattr(articles, "_BRAVE_SPACING", 0)

    class Brave:
        text, asked = LONG, []

    Brave.asked = []

    def context(title, url, **kw):
        Brave.asked.append((title, url))
        return Brave.text

    monkeypatch.setattr(articles.brave_news, "context_text", context)
    return Brave


def test_a_refused_page_falls_back_to_a_labelled_excerpt(brave, story, page):
    page.text = ""
    got = articles.open_article(story)
    assert (got["status"], got["content"], got["fetched_via"]) == ("preview", LONG, "brave")
    assert brave.asked == [("Story", "https://news.test/a")]


def test_brave_is_paid_for_once_per_story(brave, story, page):
    page.text = ""
    for retry in (False, False, True):
        assert articles.open_article(story, retry=retry)["content"] == LONG
    assert (len(brave.asked), page.calls) == (1, 2)
    page.text = LONG + "the real one"
    got = articles.open_article(story, retry=True)
    assert (got["status"], got["content"]) == ("full", page.text)


def test_brave_is_not_asked_for_a_full_article_or_when_off(brave, story, page):
    articles.open_article(story)
    store.update_settings({"brave_context_enabled": False})
    config._settings = None
    pid = pool_store.record_pool([{"title": "b", "url": "https://news.test/b", "content": "s"}])
    page.text = ""
    got = articles.open_article(pool_store.load_pool(pid)["articles"][0]["id"])
    assert (got["fetched_via"], brave.asked) == ("snippet", [])


def test_a_barely_longer_excerpt_is_not_worth_swapping_for(brave, story, page):
    page.text, brave.text = "x" * 500, "y" * 600
    assert articles.open_article(story)["content"] == page.text


# ── Concurrency and time ────────────────────────────────────────────────────


def test_simultaneous_opens_share_one_fetch(story, monkeypatch):
    release, calls = threading.Event(), []

    def slow(url, **kw):
        calls.append(url)
        release.wait(5)
        return LONG, "direct"

    monkeypatch.setattr(paywall, "fetch_best", slow)
    got = []
    taps = [
        threading.Thread(target=lambda: got.append(articles.open_article(story)))
        for _ in range(4)
    ]
    for t in taps:
        t.start()
    time.sleep(0.2)
    release.set()
    for t in taps:
        t.join(5)
    assert [g["status"] for g in got] == ["full"] * 4
    assert len(calls) == 1


def test_gives_up_at_the_limit_but_keeps_a_late_result(story, monkeypatch):
    monkeypatch.setattr(
        articles, "get_settings",
        lambda: type("S", (), {"article_open_timeout": 1})())
    release = threading.Event()

    def hang(url, **kw):
        release.wait(5)
        return LONG, "direct"

    monkeypatch.setattr(paywall, "fetch_best", hang)
    start = time.monotonic()
    got = articles.open_article(story)
    assert time.monotonic() - start < 2
    assert (got["status"], got["timed_out"]) == ("preview", True)

    fetch = articles._in_flight["https://news.test/a"]
    release.set()
    fetch.result(5)
    assert articles.open_article(story)["status"] == "full"


def test_a_crashed_fetch_does_not_block_later_opens(story, monkeypatch):
    def boom(url, **kw):
        raise RuntimeError("bad page")

    monkeypatch.setattr(paywall, "fetch_best", boom)
    assert articles.open_article(story)["status"] == "preview"
    monkeypatch.setattr(paywall, "fetch_best", lambda url, **kw: (LONG, "direct"))
    assert articles.open_article(story)["status"] == "full"


@pytest.fixture
def trickle():
    """A server that sends a byte at a time, forever inside the read timeout."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


def test_trickling_server_cannot_outlast_the_deadline(trickle, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    start = time.monotonic()
    assert feed._download_within(trickle, 0.5) is None
    assert time.monotonic() - start < 3


@pytest.mark.parametrize("encoding", ["", "gzip"])
def test_bounded_download_returns_the_whole_page(monkeypatch, encoding):
    """Chunked and compressed, in pieces too small to decode on their own."""
    page = b"<p>" + b"article text " * 20000 + b"</p>"
    body = gzip.compress(page) if encoding else page

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.end_headers()
            step = 7 if encoding else 9000
            for i in range(0, len(body), step):
                part = body[i:i + step]
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\n\r\n")

        def log_message(self, *a):
            pass

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        assert feed._download_within(url, 10) == page
    finally:
        server.shutdown()


def test_no_mirror_is_tried_after_the_deadline(monkeypatch):
    tried = []

    def slow(url, seconds, report=None):
        tried.append(url)
        time.sleep(0.2)

    monkeypatch.setattr(feed, "_download_within", slow)
    paywall.fetch_best("https://news.test/a", deadline=time.monotonic() + 0.1)
    assert tried == ["https://news.test/a"]


def test_best_short_text_survives_when_no_source_is_long_enough(monkeypatch):
    pages = {"https://news.test/a": b"teaser text", "https://1ft.io/https://news.test/a": b"hm"}
    monkeypatch.setattr(feed, "_download_url", lambda url, quiet=False: pages.get(url))
    monkeypatch.setattr(paywall, "_extract_text", lambda raw: raw.decode())
    assert paywall.fetch_best("https://news.test/a", min_chars=600) == (
        "teaser text", "direct")
    assert paywall.fetch_with_paywall_bypass("https://news.test/a") == ("", None)


# ── Pruning ─────────────────────────────────────────────────────────────────


def test_prune_drops_old_text_but_not_a_kept_story(story, page):
    articles.open_article(story)
    _age(40)
    pool_store.set_picks([story], "keep")
    assert articles.prune_texts(30) == 0
    pool_store.set_picks([story], "skip")
    assert articles.prune_texts(0) == 0
    assert articles.prune_texts(30) == 1
    assert articles.get_text("https://news.test/a") is None


def test_text_survives_its_pool_being_pruned(story, page):
    articles.open_article(story)
    pool_store.record_pool([])
    pool_store.prune_pools(1)
    assert articles.get_text("https://news.test/a")["status"] == "full"


# ── API ─────────────────────────────────────────────────────────────────────


def test_open_endpoint(client, story, page):
    path = f"/api/pools/articles/{story}/open"
    r = client.post(path, json={"url": "https://evil.test/"}, headers=AUTH)
    assert r.status_code == 200
    assert (r.get_json()["status"], r.get_json()["url"]) == ("full", "https://news.test/a")
    assert client.post(path, headers=AUTH).status_code == 200
    assert client.post("/api/pools/articles/999/open", headers=AUTH).status_code == 404


@pytest.mark.parametrize("password", [False, True])
def test_open_needs_credentials_in_both_auth_modes(client, story, page, password):
    if password:
        auth.set_password("correct horse battery")
    path = f"/api/pools/articles/{story}/open"
    assert client.post(path).status_code == 401
    assert page.calls == 0
    assert client.post(path, headers=AUTH).status_code == 200
