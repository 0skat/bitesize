"""A book from saved stories: which ones, with what text, and only once."""

import re
import zipfile

import pytest

import articles
import auth
import config
import dashboard
import issues
import main
import paywall
import pool as pool_store
import settings_store as store
import stories
from settings_store import _get_connection

LONG = "A full paragraph of the article. " * 40
AUTH = {"Authorization": "Bearer test-token"}
NOTE = "Preview only. The full article could not be loaded."


@pytest.fixture
def web(isolated_store, tmp_path, monkeypatch):
    """Replace the network and the AI. `web.pages[url]` is what a fetch finds."""
    store.init_db()
    store.update_settings({
        "ai_language": "en", "kindle_delivery_enabled": True,
        "books_delivery_enabled": False,
    })
    monkeypatch.setattr(config, "_settings", None)
    monkeypatch.setattr(main, "OUTPUT_DIR", tmp_path)

    class Web:
        pages, fetched, summarised, sent = {}, [], [], []

    Web.pages, Web.fetched, Web.summarised, Web.sent = {}, [], [], []

    def fetch(url, **kw):
        Web.fetched.append(url)
        text = Web.pages.get(url, LONG)
        return text, "direct" if text else None

    def process(arts):
        Web.summarised += [a["title"] for a in arts]
        return [{**a, "summary": "What happened. " * 8, "relevance": 50,
                 "tipo": "artigo-completo", "temas": []} for a in arts]

    monkeypatch.setattr(paywall, "fetch_best", fetch)
    monkeypatch.setattr(main, "process_articles", process)
    monkeypatch.setattr(main, "generate_section_cover", lambda *a: {})
    monkeypatch.setattr(main, "generate_global_cover", lambda *a: {})
    monkeypatch.setattr(main, "send_to_kindle", lambda p, s: Web.sent.append(p))
    return Web


def _pool(*names):
    return pool_store.record_pool([
        {"title": n, "url": f"https://n.test/{n}", "category": "Tech", "source": "News",
         "content": f"What the feed said about {n}. " * 8} for n in names])


def _save(*names):
    ids = {s["title"]: s["id"] for s in stories.load_feed(limit=100)["stories"]}
    for n in names:
        stories.set_state(ids[n], "keep")
    return ids


def _build(pool_id=None, **kw):
    return main.run_build(pool_id, store.load_settings(), **kw)


def _in_issue(issue_id):
    return sorted(a["title"] for s in issues.load_issue(issue_id)["sections"]
                  for a in s["articles"])


def _text(path):
    with zipfile.ZipFile(path) as z:
        return "".join(z.read(n).decode() for n in z.namelist() if n.endswith("html"))


# ── Which stories ───────────────────────────────────────────────────────────


def test_one_book_holds_stories_saved_on_different_days(web):
    first, second = _pool("a", "b"), _pool("c")
    _save("a", "c")
    book = _build()
    assert _in_issue(book["issue_id"]) == ["a", "c"]
    assert (book["stories"], book["previews"], book["left_out"]) == (2, 0, [])
    assert {p["built_issue_id"] for p in pool_store.list_pools()} == {book["issue_id"]}
    assert first != second and len(web.sent) == 1


def test_the_next_book_does_not_repeat_them(web):
    _pool("a", "b")
    _save("a")
    _build()
    assert _build() is None
    _save("b")
    assert _in_issue(_build()["issue_id"]) == ["b"]
    assert _in_issue(_build(include_published=True)["issue_id"]) == ["a", "b"]


def test_a_published_story_offered_again_stays_published(web):
    _pool("a")
    _save("a")
    _build()
    again = _pool("a")
    copy = pool_store.load_pool(again)["articles"][0]["id"]
    pool_store.set_picks([copy], "keep")
    assert _build() is None
    assert _build(again) is None


def test_one_pool_can_still_be_built_alone(web):
    _pool("a")
    second = _pool("b")
    _save("a", "b")
    assert _in_issue(_build(second)["issue_id"]) == ["b"]
    assert stories.saved_counts() == {"waiting": 1, "published": 1}


def test_books_made_before_the_marker_existed_are_recognised(web, tmp_path):
    _pool("a", "b")
    _save("a", "b")
    issues.record_issue(tmp_path / "old.epub", {"Tech": [
        {"title": "a", "url": "https://n.test/a"}]})
    with _get_connection() as conn:
        conn.execute("ALTER TABLE pool_articles DROP COLUMN published_issue_id")
    assert [a["title"] for a in stories.saved_articles()] == ["b"]


# ── Their text ──────────────────────────────────────────────────────────────


def test_an_opened_article_is_not_downloaded_again(web):
    _pool("a", "b")
    ids = _save("a", "b")
    articles.open_article(ids["a"])
    _build()
    assert sorted(web.fetched) == ["https://n.test/a", "https://n.test/b"]


def test_a_snippet_is_labelled_and_never_called_a_full_article(web):
    _pool("a", "b")
    _save("a", "b")
    web.pages["https://n.test/b"] = ""
    book = _build()
    assert book["previews"] == 1
    assert _text(book["path"]).count(NOTE) == 1
    # A rebuild works from what was stored, and must not lose the label.
    issues.rebuild_issue(book["issue_id"], deliver=False)
    assert _text(book["path"]).count(NOTE) == 1


def test_the_ai_cannot_promote_a_preview_to_a_full_article(isolated_store):
    from tags import normalize_tags

    art = {"title": "t", "content": LONG, "body_status": "preview"}
    assert normalize_tags(art, {"tipo": "artigo-completo"})["tipo"] == "resumo"


def test_previews_can_be_left_out_and_stay_saved(web):
    store.update_settings({"book_include_previews": False})
    _pool("a", "b")
    _save("a", "b")
    web.pages["https://n.test/b"] = ""
    book = _build()
    assert (_in_issue(book["issue_id"]), book["left_out"]) == (["a"], ["b"])
    assert stories.saved_counts() == {"waiting": 1, "published": 1}


def test_a_headline_with_no_text_is_never_summarised(web):
    pool_store.record_pool([{"title": "bare", "url": "https://n.test/bare"}])
    _save("bare")
    web.pages["https://n.test/bare"] = ""
    assert _build() is None
    assert web.summarised == []


def test_brave_text_counts_as_a_preview_and_spares_full_articles(web, monkeypatch):
    asked = []

    def context(title, url, **kw):
        asked.append(title)
        return "Chosen passages. " * 200

    store.update_settings({"brave_context_enabled": True})
    monkeypatch.setattr(main.brave_news, "api_key", lambda s=None: "k")
    monkeypatch.setattr(main.brave_news, "context_text", context)
    _pool("a", "b")
    _save("a", "b")
    web.pages.update({"https://n.test/a": "x" * 700, "https://n.test/b": ""})
    book = _build()
    assert (asked, book["previews"]) == (["b"], 1)
    assert "Chosen passages." in _text(book["path"])


def test_the_unattended_run_labels_previews_too(web, monkeypatch):
    monkeypatch.setattr(main, "fetch_article_content",
                        lambda url: LONG if url.endswith("a") else "")
    arts = [{"title": n, "url": n, "content": "snippet"} for n in "ab"]
    main.fetch_bodies(arts)
    assert [a["body_status"] for a in arts] == ["full", "preview"]


# ── Delivery and API ────────────────────────────────────────────────────────


def test_failed_kindle_delivery_keeps_the_book(web, monkeypatch):
    import smtplib

    import kindle

    def refuse(*a, **kw):
        raise OSError("mail server down")

    monkeypatch.setattr(smtplib, "SMTP", refuse)
    monkeypatch.setattr(smtplib, "SMTP_SSL", refuse)
    monkeypatch.setattr(main, "send_to_kindle", kindle.send_to_kindle)
    store.update_settings({"kindle_email": "k@kindle.test", "smtp_user": "u@x.test",
                           "smtp_password": "p"})
    _pool("a")
    _save("a")
    assert _build()["path"].exists()
    assert stories.saved_counts() == {"waiting": 0, "published": 1}


@pytest.fixture
def client(web, tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "DASHBOARD_TOKEN", "test-token")
    monkeypatch.setattr(auth, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(auth, "SECRET_FILE", tmp_path / "secret")
    return dashboard.app.test_client()


def test_api_counts_then_builds_then_marks(client):
    _pool("a")
    _pool("b")
    _save("a", "b")
    assert client.get("/api/book").get_json() == {"waiting": 2, "published": 0}
    assert client.post("/api/book/build", json={}).status_code == 401
    built = client.post("/api/book/build", json={}, headers=AUTH).get_json()
    assert (built["ok"], built["stories"]) == (True, 2)
    assert re.search(r"\.epub$", built["epub_name"])
    assert client.get("/api/book").get_json() == {"waiting": 0, "published": 2}
    assert all(s["in_book"] for s in client.get("/api/feed").get_json()["stories"])
    assert client.post("/api/book/build", json={}, headers=AUTH).status_code == 400


def test_api_refuses_a_second_build_while_one_runs(client):
    with dashboard._build_lock:
        assert client.post("/api/book/build", json={}, headers=AUTH).status_code == 409
