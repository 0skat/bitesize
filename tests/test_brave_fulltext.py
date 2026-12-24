"""Why a page gave no article, and the script that counts it."""

import importlib.util
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import articles
import config
import page_check
import paywall
import pool as pool_store
import settings_store as store
from settings_store import _get_connection

ROOT = Path(__file__).parent.parent
SENTENCE = "The committee met on Tuesday and agreed a plan for the harbour wall. "
KEY = "BSA-very-secret-key"


def _ld(**fields):
    data = {"@context": "https://schema.org", "@type": "NewsArticle", **fields}
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'.encode()


def _page(body="", head=b""):
    return b"<html><head><title>Story</title>" + head + (
        f"</head><body><article><p>{body}</p></article></body></html>").encode()


PAGES = {
    "/full": (200, _page(SENTENCE * 20)),
    "/refused": (403, b"no"),
    "/gone": (404, b"no"),
    "/broken": (503, b"no"),
    "/check": (200, b"<html><title>Just a moment...</title><body>Wait</body></html>"),
    "/paid": (200, _page("The first lines only.",
                         _ld(isAccessibleForFree=False))),
    "/empty": (200, _page("Loading")),
    "/marked": (200, _page(SENTENCE * 20, _ld(isAccessibleForFree=False))),
}


@pytest.fixture
def site(monkeypatch):
    """A local web server with one page per way an open can end."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/slow":
                time.sleep(1)
            status, body = PAGES.get(self.path, (200, b""))
            self.send_response(status)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def live(isolated_store, monkeypatch):
    store.init_db()
    monkeypatch.setattr(config, "_settings", None)
    monkeypatch.setattr(store, "DB_PATH", store.DB_PATH)   # the script moves it


# ── Reasons ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path,reason,status", [
    ("/full", None, 200),
    ("/refused", page_check.REFUSED, 403),
    ("/gone", page_check.MISSING, 404),
    ("/broken", page_check.SERVER, 503),
    ("/check", page_check.REFUSED, 200),
    ("/paid", page_check.PAYWALLED, 200),
    ("/empty", page_check.NO_TEXT, 200),
])
def test_every_failure_says_why(live, site, path, reason, status):
    report = {}
    paywall.fetch_best(site + path, min_chars=600,
                       deadline=time.monotonic() + 5, report=report)
    assert (report.get("reason"), report["http_status"]) == (reason, status)


def test_slow_and_unreachable_sites_are_told_apart(live, site):
    for url, reason in ((site + "/slow", page_check.TIMEOUT),
                        ("http://127.0.0.1:1/", page_check.UNREACHABLE)):
        report = {}
        paywall.fetch_best(url, deadline=time.monotonic() + 0.5, report=report)
        assert report["reason"] == reason


def test_the_reason_is_stored_and_returned(live, site):
    pid = pool_store.record_pool([{"title": "x", "url": site + "/refused", "content": "s"}])
    story = pool_store.load_pool(pid)["articles"][0]["id"]
    for _ in range(2):
        got = articles.open_article(story)
        assert (got["status"], got["reason"], got["http_status"]) == (
            "preview", "refused", 403)


def test_articles_stored_before_reasons_existed_still_open(live):
    with _get_connection() as conn:
        conn.execute("CREATE TABLE article_texts (url TEXT PRIMARY KEY, status TEXT NOT NULL,"
                     " content TEXT NOT NULL DEFAULT '', fetched_via TEXT NOT NULL DEFAULT '',"
                     " fetched_at TEXT NOT NULL)")
        conn.execute("INSERT INTO article_texts VALUES ('u', 'full', 'text', 'direct', '2026')")
    assert (articles.get_text("u")["content"], articles.get_text("u")["reason"]) == ("text", "")


@pytest.mark.parametrize("raw,paid", [
    (_ld(isAccessibleForFree=False), True),
    (_ld(isAccessibleForFree="False"), True),
    (_ld(isAccessibleForFree=True), False),
    (_ld(**{"@type": "WebPage", "@graph": [
        {"@type": ["ReportageNewsArticle"], "isAccessibleForFree": False}]}), True),
    (_ld(**{"@type": "WebSite"}, isAccessibleForFree=False), False),
    (b'<script type="application/ld+json">{isAccessibleForFree</script>', False),
])
def test_paid_articles_are_recognised_from_the_page_data(raw, paid):
    assert page_check.marked_paid(raw) is paid


# ── The script ──────────────────────────────────────────────────────────────


@pytest.fixture
def script(live, site, tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "brave_fulltext", ROOT / "scripts" / "brave-fulltext.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    store.update_settings({
        "brave_api_key": KEY, "brave_queries": "Tech = chips\nWorld = news",
        "article_open_timeout": 2})
    monkeypatch.setattr(module, "OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(module, "load_env", lambda: None)
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    found = {"Tech": ["/full", "/refused", "/paid"], "World": ["/marked", "/full", "/empty"]}
    monkeypatch.setattr(module.brave_news, "search_news", lambda query, **kw: [
        {"url": site + p, "title": p} for p in found["Tech" if query == "chips" else "World"]])
    monkeypatch.setattr(module.brave_news, "context_text",
                        lambda title, url, **kw: "x" * 900 if title == "/refused" else "")

    def run(*args):
        monkeypatch.setattr("sys.argv", ["brave-fulltext.py", *args])
        return module.main()
    return run


def _dump(path):
    with sqlite3.connect(path) as conn:
        return list(conn.iterdump())


def test_script_counts_results_and_touches_nothing(script, capsys):
    path = store.DB_PATH          # the script points this at its copy
    before = _dump(path)
    assert script("--context") == 0
    out = capsys.readouterr().out
    assert "Full article: 2/5 (40%)" in out          # /full counted once
    assert "marks it as paid: 1" in out
    assert "| refused 403 | 1 |" in out
    assert "| paywalled | 1 |" in out
    assert "| no_text | 1 |" in out
    assert "for 1/3 (33%) of the rest" in out
    assert "brave_context_enabled: 3/5 (60%)" in out
    assert KEY not in out and KEY[-4:] not in out
    assert _dump(path) == before


def test_script_can_repeat_the_same_stories_without_a_key(script, tmp_path, capsys):
    assert script("--limit", "2") == 0
    saved = next((tmp_path / "out" / "logs").glob("*.json"))
    assert KEY not in saved.read_text()
    assert {r["title"] for r in json.loads(saved.read_text())} == {"/full", "/marked"}
    store.DB_PATH = tmp_path / "none.db"       # no database, so no key
    assert script("--again", str(saved)) == 0
    assert "Full article: 2/2 (100%)" in capsys.readouterr().out
