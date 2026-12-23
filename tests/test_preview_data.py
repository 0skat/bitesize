"""What a pool keeps about a story: real dates, origin, picture, clean previews."""

import time

import pytest

import articles
import brave_news
import feed
import main
import pool as pool_store
import settings_store as store


def _rss(items: str) -> bytes:
    return (
        '<?xml version="1.0"?><rss version="2.0" '
        'xmlns:media="http://search.yahoo.com/mrss/"><channel><title>T</title>'
        f"{items}</channel></rss>"
    ).encode()


def _item(extra: str = "", body: str = "Body") -> str:
    return (
        "<item><title>Story</title><link>https://news.test/2026/a</link>"
        f"<description><![CDATA[{body}]]></description>{extra}</item>"
    )


def _fetch(monkeypatch, *args, **kw):
    monkeypatch.setattr(feed, "_download_url", lambda url: _rss(_item(*args, **kw)))
    return feed.fetch_feed("News", "https://news.test/rss")[0]


# ── Dates ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tz", ["UTC", "America/Mexico_City", "Asia/Tokyo"])
def test_rss_dates_are_right_in_any_timezone(monkeypatch, tz):
    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        art = _fetch(monkeypatch, "<pubDate>Fri, 06 Nov 2026 09:00:00 GMT</pubDate>")
        assert art["published_ts"] == 1793955600
        assert art["published"] == time.strftime("%H:%M", time.localtime(1793955600))
    finally:
        monkeypatch.undo()
        time.tzset()


def test_missing_date_stays_unknown(monkeypatch):
    art = _fetch(monkeypatch)
    assert (art["published_ts"], art["published"]) == (0, "")


# ── Images ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("extra, body, want", [
    ('<media:content url="https://i.test/s.jpg" medium="image" width="140"/>'
     '<media:content url="https://i.test/l.jpg" medium="image" width="700"/>', "x",
     "https://i.test/l.jpg"),
    ('<media:content url="https://i.test/v.mp4" type="video/mp4"/>'
     '<media:thumbnail url="https://i.test/t.jpg"/>', "x", "https://i.test/t.jpg"),
    ('<enclosure url="https://i.test/e.png" type="image/png" length="1"/>', "x",
     "https://i.test/e.png"),
    ('<enclosure url="https://i.test/pod.mp3" type="audio/mpeg" length="1"/>', "x", ""),
    ("", '<img src="https://t.test/p.gif" width="1" height="1"><img src="/pic.jpg">',
     "https://news.test/pic.jpg"),
    ("", '<img src="data:image/png;base64,AAAA">', ""),
    ("", "no picture", ""),
])
def test_rss_image(monkeypatch, extra, body, want):
    assert _fetch(monkeypatch, extra, body)["image_url"] == want


@pytest.mark.parametrize("thumb, want", [
    ({"src": "https://imgs.test/s", "original": "https://p.test/o.jpg"}, "https://imgs.test/s"),
    ({"original": "https://p.test/o.jpg"}, "https://p.test/o.jpg"),
    ({"src": "javascript:alert(1)"}, ""),
    ("https://not-a-dict.test", ""),
    (None, ""),
])
def test_brave_image(thumb, want):
    art = brave_news._to_article({"title": "T", "url": "https://a.test", "thumbnail": thumb})
    assert art["image_url"] == want


# ── Brave text ──────────────────────────────────────────────────────────────


def test_brave_text_is_clean_and_split():
    art = brave_news._to_article({
        "title": "Peso &amp; <strong>dollar</strong>",
        "url": "https://a.test",
        "description": "The <strong>peso</strong>, up &#x27;again&#x27;.",
        "extra_snippets": ["Use &lt;div&gt; tags.", "The peso, up 'again'.", ""],
    })
    assert art["title"] == "Peso & dollar"
    assert art["preview"] == "The peso, up 'again'."
    assert art["extra_snippets"] == ["Use <div> tags."]
    assert art["content"] == art["rss_snippet"] == "The peso, up 'again'. Use <div> tags."


def test_brave_result_with_only_extras_still_has_a_preview():
    art = brave_news._to_article(
        {"title": "T", "url": "https://a.test", "extra_snippets": ["One.", "Two."]})
    assert (art["preview"], art["extra_snippets"]) == ("One.", ["Two."])


# ── The pool ────────────────────────────────────────────────────────────────


def _brave_pool():
    art = brave_news._to_article({
        "title": "T", "url": "https://a.test/1", "page_age": "2026-11-06T09:00:00Z",
        "description": "The description.", "extra_snippets": ["Fragment."],
        "thumbnail": {"src": "https://imgs.test/s"},
    })
    pid = pool_store.record_pool([art])
    return pid, pool_store.load_pool(pid)["articles"][0]


def test_pool_card_has_date_origin_image_and_one_description(isolated_store):
    _, card = _brave_pool()
    assert card["published_ts"] == 1793955600
    assert (card["via"], card["image_url"]) == ("brave", "https://imgs.test/s")
    assert card["snippet"] == "The description."


def test_reader_and_build_still_get_every_snippet(isolated_store, monkeypatch):
    pid, card = _brave_pool()
    monkeypatch.setattr(articles.paywall, "fetch_best", lambda url, **kw: ("", None))
    assert articles.open_article(card["id"])["content"] == "The description.\nFragment."

    pool_store.set_picks([card["id"]], "keep")
    picked = pool_store.picked_articles(pid)[0]
    assert picked["content"] == picked["rss_snippet"] == "The description. Fragment."


def test_long_preview_is_cut_between_words(isolated_store):
    pid = pool_store.record_pool([{"title": "T", "content": "word " * 200}])
    snippet = pool_store.load_pool(pid)["articles"][0]["snippet"]
    assert snippet.endswith("word…") and len(snippet) <= 401


def test_a_pool_from_before_these_columns_still_works(isolated_store):
    with store._get_connection() as conn:
        conn.executescript("""
            CREATE TABLE pools (id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL, candidate_count INTEGER NOT NULL DEFAULT 0,
                built_issue_id INTEGER);
            CREATE TABLE pool_articles (id INTEGER PRIMARY KEY AUTOINCREMENT,
                pool_id INTEGER NOT NULL REFERENCES pools(id) ON DELETE CASCADE,
                section TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL DEFAULT 0,
                pick INTEGER NOT NULL DEFAULT 0, title TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
                published TEXT NOT NULL DEFAULT '', rss_snippet TEXT NOT NULL DEFAULT '',
                prefilter_score INTEGER NOT NULL DEFAULT 0);
            INSERT INTO pools (created_at) VALUES ('2026-11-06T06:50:00');
            INSERT INTO pool_articles (pool_id, pick, title, published, rss_snippet)
                VALUES (1, 1, 'Old', '09:15', 'Old text');
        """)
    card = pool_store.load_pool(1)["articles"][0]
    assert (card["title"], card["published"], card["pick"]) == ("Old", "09:15", "keep")
    assert (card["published_ts"], card["via"], card["image_url"]) == (0, "", "")
    assert pool_store.picked_articles(1)[0]["content"] == "Old text"
    pool_store.record_pool([{"title": "New", "published_ts": 5}])
    assert pool_store.load_pool(2)["articles"][0]["published_ts"] == 5


def test_dates_and_images_survive_from_feed_to_pool(isolated_store, monkeypatch):
    monkeypatch.setattr(feed, "_download_url", lambda url: _rss(_item(
        "<pubDate>Fri, 06 Nov 2026 09:00:00 GMT</pubDate>"
        '<media:thumbnail url="https://i.test/t.jpg"/>')))
    pid = main.run_pool({"World": {"News": "https://news.test/rss"}}, store.Settings())
    card = pool_store.load_pool(pid)["articles"][0]
    assert (card["published_ts"], card["via"], card["image_url"]) == (
        1793955600, "rss", "https://i.test/t.jpg")
