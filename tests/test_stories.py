"""The feed: many pools read as one list, with saved, hidden and read state."""

import pytest

import auth
import dashboard
import paywall
import pool as pool_store
import stories
from settings_store import _get_connection

AUTH = {"Authorization": "Bearer test-token"}


def _pool(*names, day=None, section="Tech"):
    pid = pool_store.record_pool([
        {"title": n, "url": f"https://n.test/{n}", "category": section, "content": n}
        for n in names
    ])
    if day:
        with _get_connection() as conn:
            conn.execute("UPDATE pools SET created_at = ? WHERE id = ?",
                         (f"{day}T07:45:00", pid))
    return pid


def _titles(**kw):
    return [s["title"] for s in stories.load_feed(**kw)["stories"]]


def _id(title, view="all"):
    return next(s["id"] for s in stories.load_feed(view=view, limit=100)["stories"]
                if s["title"] == title)


# ── The list ────────────────────────────────────────────────────────────────


def test_feed_spans_pools_newest_day_first_in_rank_order(isolated_store):
    _pool("a", "b", day="2026-11-05")
    _pool("c", "d", day="2026-11-06")
    feed = stories.load_feed()
    assert [(s["title"], s["day"]) for s in feed["stories"]] == [
        ("c", "2026-11-06"), ("d", "2026-11-06"), ("a", "2026-11-05"), ("b", "2026-11-05")]


def test_a_repeated_url_shows_once_on_its_first_day(isolated_store):
    _pool("a", "b", day="2026-11-05")
    _pool("b", "c", day="2026-11-06")
    assert _titles() == ["c", "a", "b"]


def test_stories_without_a_url_are_not_merged(isolated_store):
    pool_store.record_pool([{"title": "x"}, {"title": "y"}])
    assert _titles() == ["x", "y"]


def test_empty_feed(isolated_store):
    feed = stories.load_feed()
    assert (feed["stories"], feed["next_cursor"], feed["sections"]) == ([], "", [])
    assert feed["first_run"]


def test_a_feed_with_everything_hidden_is_not_a_first_run(isolated_store):
    _pool("a")
    stories.set_state(_id("a"), "skip")
    feed = stories.load_feed()
    assert (feed["stories"], feed["first_run"]) == ([], False)


def test_pages_cover_everything_even_when_stories_are_hidden_between(isolated_store):
    _pool(*"abcde", day="2026-11-05")
    _pool(*"fgh", day="2026-11-06")
    got, cursor = [], ""
    while True:
        page = stories.load_feed(limit=3, cursor=cursor)
        got += [s["title"] for s in page["stories"]]
        stories.set_state(page["stories"][0]["id"], "skip")
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert got == list("fghabcde")


def test_section_filter_and_counts(isolated_store):
    _pool("a", "b")
    _pool("c", section="Art")
    assert _titles(section="Art") == ["c"]
    assert stories.load_feed(section="Art")["sections"] == [
        {"name": "Art", "count": 1}, {"name": "Tech", "count": 2}]


# ── State ───────────────────────────────────────────────────────────────────


def test_views(isolated_store):
    _pool("a", "b", "c", "d")
    stories.set_state(_id("a"), "keep")
    stories.set_state(_id("b"), "skip")
    stories.mark_read(_id("c"))
    assert _titles() == ["a", "c", "d"]
    assert _titles(view="unread") == ["a", "d"]
    assert _titles(view="saved") == ["a"]
    assert _titles(view="hidden") == ["b"]


def test_picks_made_before_the_feed_carry_over(isolated_store):
    pid = _pool("a", "b")
    ids = [a["id"] for a in pool_store.load_pool(pid)["articles"]]
    pool_store.set_picks([ids[0]], "keep")
    pool_store.set_picks([ids[1]], "skip")
    assert (_titles(view="saved"), _titles(view="hidden")) == (["a"], ["b"])


def test_a_pick_on_a_later_copy_counts_and_can_be_undone(isolated_store):
    _pool("a")
    later = _pool("a")
    pool_store.set_picks([pool_store.load_pool(later)["articles"][0]["id"]], "keep")
    assert _titles(view="saved") == ["a"]
    stories.set_state(_id("a"), "undecided")
    assert _titles(view="saved") == []


def test_saving_a_repeated_story_puts_it_in_one_build(isolated_store):
    pools = [_pool("a"), _pool("a")]
    stories.set_state(_id("a"), "keep")
    assert sum(len(pool_store.picked_articles(p)) for p in pools) == 1


def test_hidden_story_stays_hidden_when_offered_again(isolated_store):
    _pool("a")
    stories.set_state(_id("a"), "skip")
    _pool("a", "b")
    pool_store.prune_pools(1)
    assert _titles() == ["b"]


def test_saved_story_survives_pruning_until_unsaved(isolated_store):
    _pool("a", "b")
    stories.set_state(_id("a"), "keep")
    _pool("c")
    assert pool_store.prune_pools(1) == 0
    assert _titles() == ["c", "a"]
    stories.set_state(_id("a"), "undecided")
    assert pool_store.prune_pools(1) == 1
    assert _titles() == ["c"]


# ── API ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def client(isolated_store, tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "DASHBOARD_TOKEN", "test-token")
    monkeypatch.setattr(auth, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(auth, "SECRET_FILE", tmp_path / "secret")
    return dashboard.app.test_client()


def test_api_save_and_list(client):
    _pool("a", "b")
    url = f"/api/feed/{_id('a')}"
    assert client.put(url, json={"pick": "keep"}).status_code == 401
    assert client.put(url, json={"pick": "keep"}, headers=AUTH).status_code == 200
    saved = client.get("/api/feed?view=saved").get_json()["stories"]
    assert [(s["title"], s["pick"], s["read"]) for s in saved] == [("a", "keep", False)]


@pytest.mark.parametrize("query", ["view=nope", "cursor=1.2", "cursor=a.b.c"])
def test_api_rejects_bad_queries(client, query):
    assert client.get(f"/api/feed?{query}").status_code == 400


def test_api_rejects_bad_state_changes(client):
    _pool("a")
    url = f"/api/feed/{_id('a')}"
    assert client.put(url, json={"pick": "love"}, headers=AUTH).status_code == 400
    assert client.put(url, json=["keep"], headers=AUTH).status_code == 400
    assert client.put("/api/feed/999", json={"pick": "keep"}, headers=AUTH).status_code == 404


def test_opening_an_article_marks_it_read(client, monkeypatch):
    monkeypatch.setattr(paywall, "fetch_best", lambda url, **kw: ("text " * 200, "direct"))
    _pool("a", "b")
    client.post(f"/api/pools/articles/{_id('a')}/open", headers=AUTH)
    assert _titles(view="unread") == ["b"]
    _pool("a", "c")
    assert _titles(view="unread") == ["c", "b"]


def test_feed_script_never_inserts_html(client):
    js = client.get("/feed.js").get_data(as_text=True)
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in js
    assert "webUrl(story.image_url)" in js


def test_every_page_is_in_the_menu_and_starts_on_the_feed(client):
    """Pages are matched by name across three places; a typo strands one."""
    import re

    html = client.get("/").get_data(as_text=True)
    js = client.get("/views.js").get_data(as_text=True)
    panels = re.findall(r'id="panel-(\w+)"', html)
    pages = re.findall(r"^  (\w+): \{ title:", js, re.M)
    assert set(pages) | {"feed"} == set(panels)
    for name in pages:
        assert f'href="#/{name}" data-page="{name}"' in html
        assert f'id="{name}-status"' in html
    assert re.findall(r'id="panel-(\w+)" class="panel active"', html) == ["feed"]
