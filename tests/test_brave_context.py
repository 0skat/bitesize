"""Brave's LLM Context endpoint as a fallback body source.

The news endpoint returns a description and a few snippets — measured at a
median of 471 characters — so a story whose own page refuses us reached the
EPUB as a stub plus a link out to a browser, which defeats the point of an
offline book. The context endpoint returns page content Brave has already
extracted, and measured against our own extraction it wins exactly where ours
fails:

    This Is Anfield   117 chars ours ->  2161 Brave
    artnet            182 chars ours ->  2202 Brave
    NPR             18031 chars ours ->  3464 Brave

Hence "longer wins": the fallback can only ever improve a body, which is what
lets it run on every host without an allowlist. No test here touches the
network.
"""

import pytest

import brave_news


class _Response:
    def __init__(self, payload=None, status=200, raises=None):
        self._payload = payload if payload is not None else {}
        self.status_code = status
        self.ok = 200 <= status < 300
        self._raises = raises

    def json(self):
        if self._raises:
            raise self._raises
        return self._payload


def _grounding(url, snippets):
    return {"grounding": {"generic": [{"title": "t", "url": url,
                                       "snippets": snippets}]}}


@pytest.fixture
def stub(monkeypatch):
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append({"url": url, "params": params, "headers": headers})
        return fake_get.response

    fake_get.response = _Response(
        _grounding("https://thehill.com/a/story", ["# Headline", "Body text here."])
    )
    monkeypatch.setattr(brave_news.requests, "get", fake_get)
    return fake_get, calls


# ── The request ─────────────────────────────────────────────────────────────


def test_it_calls_the_context_endpoint_not_news_search(stub):
    _, calls = stub
    brave_news.context_text("Headline", "https://thehill.com/a/story", key="k")
    assert calls[0]["url"] == brave_news.CONTEXT_ENDPOINT
    assert calls[0]["url"] != brave_news.ENDPOINT
    assert calls[0]["headers"]["X-Subscription-Token"] == "k"


def test_the_headline_is_the_query(stub):
    """The endpoint takes a query, not a URL — the headline is what we have."""
    _, calls = stub
    brave_news.context_text("Inside AI giants' war rooms",
                            "https://thehill.com/a/story", key="k")
    assert calls[0]["params"]["q"] == "Inside AI giants' war rooms"


def test_token_and_snippet_budgets_are_clamped_to_braves_ceilings(stub):
    _, calls = stub
    brave_news.context_text("t", "https://thehill.com/a/story", key="k",
                            max_tokens=10**9, max_snippets=10**9)
    assert calls[0]["params"]["maximum_number_of_tokens"] == brave_news.MAX_CONTEXT_TOKENS
    assert calls[0]["params"]["maximum_number_of_snippets"] == brave_news.MAX_CONTEXT_SNIPPETS
    brave_news.context_text("t", "https://thehill.com/a/story", key="k", max_tokens=1)
    assert calls[-1]["params"]["maximum_number_of_tokens"] == 1024


def test_no_key_or_no_title_makes_no_request(stub):
    _, calls = stub
    assert brave_news.context_text("t", "https://x.test/a", key="") == ""
    assert brave_news.context_text("", "https://x.test/a", key="k") == ""
    assert brave_news.context_text("t", "", key="k") == ""
    assert calls == []


# ── Only the article we asked for ───────────────────────────────────────────


def test_only_the_matching_url_is_used(stub):
    """Another publisher's text must never become this article's body."""
    fake, _ = stub
    fake.response = _Response(
        _grounding("https://someone-else.test/other", ["Wrong article text."])
    )
    assert brave_news.context_text("t", "https://thehill.com/a/story", key="k") == ""


def test_scheme_www_and_trailing_slash_do_not_cause_a_miss(stub):
    fake, _ = stub
    fake.response = _Response(
        _grounding("http://www.thehill.com/a/story/", ["Real body text."])
    )
    out = brave_news.context_text("t", "https://thehill.com/a/story", key="k")
    assert out == "Real body text."


def test_a_different_path_on_the_same_host_is_not_a_match(stub):
    fake, _ = stub
    fake.response = _Response(
        _grounding("https://thehill.com/a/different-story", ["Other story."])
    )
    assert brave_news.context_text("t", "https://thehill.com/a/story", key="k") == ""


def test_the_match_is_found_in_any_grounding_bucket(stub):
    fake, _ = stub
    fake.response = _Response({"grounding": {
        "map": [],
        "generic": [{"url": "https://thehill.com/a/story", "snippets": ["Found."]}],
    }})
    assert brave_news.context_text("t", "https://thehill.com/a/story", key="k") == "Found."


# ── The text is fit for the EPUB ────────────────────────────────────────────


def test_markdown_headings_and_chunk_rules_are_stripped(stub):
    """The EPUB escapes what it renders, so a literal '## x' would be printed."""
    fake, _ = stub
    fake.response = _Response(_grounding("https://x.test/a", [
        "# Inside the war rooms\nFirst paragraph.",
        "---",
        "## State of AI\n* A bullet point\nSecond paragraph.",
    ]))
    out = brave_news.context_text("t", "https://x.test/a", key="k")
    assert "#" not in out and "---" not in out
    assert "Inside the war rooms" in out
    assert "A bullet point" in out
    # One paragraph per line is what _body_paragraphs expects.
    assert "First paragraph." in out.split("\n")


def test_blank_snippets_do_not_become_empty_paragraphs(stub):
    fake, _ = stub
    fake.response = _Response(_grounding("https://x.test/a", ["", "  ", "Real."]))
    assert brave_news.context_text("t", "https://x.test/a", key="k") == "Real."


# ── Failure never aborts the build ──────────────────────────────────────────


@pytest.mark.parametrize("status", [401, 404, 422, 429, 500])
def test_an_http_error_returns_nothing_and_raises_nothing(stub, status):
    fake, _ = stub
    fake.response = _Response({}, status=status)
    assert brave_news.context_text("t", "https://x.test/a", key="k") == ""


def test_a_network_error_returns_nothing(stub, monkeypatch):
    def boom(*a, **kw):
        raise brave_news.requests.RequestException("down")

    monkeypatch.setattr(brave_news.requests, "get", boom)
    assert brave_news.context_text("t", "https://x.test/a", key="k") == ""


def test_junk_payloads_return_nothing(stub):
    fake, _ = stub
    for payload in ({}, {"grounding": None}, {"grounding": {"generic": "nope"}},
                    {"grounding": {"generic": [None, 7]}}):
        fake.response = _Response(payload)
        assert brave_news.context_text("t", "https://x.test/a", key="k") == ""
    fake.response = _Response(raises=ValueError("not json"))
    assert brave_news.context_text("t", "https://x.test/a", key="k") == ""


# ── The backfill pass ───────────────────────────────────────────────────────


def _art(title, url, content):
    return {"title": title, "url": url, "content": content,
            "rss_snippet": "", "category": "World"}


def test_it_is_off_by_default(isolated_store):
    import main
    import settings_store as store

    store.init_db()
    settings = store.load_settings()
    assert settings.brave_context_enabled is False
    assert main._brave_context_backfill([_art("t", "https://x.test/a", "")],
                                        settings) == 0


@pytest.fixture
def context_on(isolated_store, monkeypatch):
    import config
    import settings_store as store

    store.init_db()
    store.set_setting("brave_context_enabled", "1")
    store.set_setting("brave_api_key", "k")
    monkeypatch.setattr(config, "_settings", None)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    return store.load_settings()


def test_only_stubs_are_retried(context_on, monkeypatch):
    """A body we already extracted well must not cost a request."""
    import main

    asked = []
    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: asked.append(u) or "x" * 5000)
    good = _art("Good", "https://good.test/a", "y" * 4000)
    stub = _art("Stub", "https://stub.test/a", "z" * 100)

    main._brave_context_backfill([good, stub], context_on)
    assert asked == ["https://stub.test/a"]
    assert good["content"] == "y" * 4000


def test_a_shorter_result_is_rejected(context_on, monkeypatch):
    """The NPR case: Brave had 3464 chars where our own fetch had 18031."""
    import main

    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: "short result")
    art = _art("t", "https://x.test/a", "o" * 500)
    assert main._brave_context_backfill([art], context_on) == 0
    assert art["content"] == "o" * 500, "a worse body must never be installed"


def test_a_longer_result_replaces_the_stub_and_keeps_the_snippet(context_on, monkeypatch):
    import main

    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: "A" * 3000)
    art = _art("t", "https://x.test/a", "stub body")
    assert main._brave_context_backfill([art], context_on) == 1
    assert art["content"] == "A" * 3000
    assert art["rss_snippet"] == "stub body", "the original text is not lost"
    assert art["via_context"] == "brave"


def test_an_article_with_no_url_or_title_is_skipped(context_on, monkeypatch):
    import main

    asked = []
    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: asked.append(u) or "x" * 2000)
    main._brave_context_backfill(
        [_art("", "https://x.test/a", ""), _art("t", "", "")], context_on)
    assert asked == []


def test_no_key_means_no_request(isolated_store, monkeypatch):
    import config
    import main
    import settings_store as store

    store.init_db()
    store.set_setting("brave_context_enabled", "1")
    monkeypatch.setattr(config, "_settings", None)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)

    asked = []
    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: asked.append(u) or "x")
    assert main._brave_context_backfill(
        [_art("t", "https://x.test/a", "")], store.load_settings()) == 0
    assert asked == []


def test_fetch_bodies_runs_the_backfill_and_counts_it(context_on, monkeypatch):
    import main

    monkeypatch.setattr(main, "fetch_article_content", lambda url: "")
    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: "B" * 2500)
    art = _art("t", "https://x.test/a", "")
    assert main.fetch_bodies([art]) == 1
    assert art["content"] == "B" * 2500


def test_a_crash_in_the_backfill_does_not_abort_the_build(context_on, monkeypatch):
    import main

    monkeypatch.setattr(main, "fetch_article_content", lambda url: "x" * 3000)
    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    art = _art("t", "https://x.test/a", "")
    assert main.fetch_bodies([art]) == 1, "the direct fetch still counts"
    assert art["content"] == "x" * 3000


def test_a_marginal_gain_is_not_worth_discarding_our_extraction(context_on, monkeypatch):
    """Measured live: Bloomberg +12 chars, Al Jazeera +11. Noise, not a win."""
    import main

    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: "x" * 375)
    art = _art("t", "https://bloomberg.test/a", "o" * 363)
    assert main._brave_context_backfill([art], context_on) == 0
    assert art["content"] == "o" * 363


def test_a_real_gain_still_wins(context_on, monkeypatch):
    """Measured live: The Hill 335 -> 4616."""
    import main

    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: "x" * 4616)
    art = _art("t", "https://thehill.test/a", "o" * 335)
    assert main._brave_context_backfill([art], context_on) == 1
    assert len(art["content"]) == 4616


def test_the_margin_is_configurable(context_on, monkeypatch):
    import main
    import settings_store as store

    store.set_setting("brave_context_min_gain", "10")
    monkeypatch.setattr(main.brave_news, "context_text",
                        lambda t, u, **kw: "x" * 375)
    art = _art("t", "https://bloomberg.test/a", "o" * 363)
    assert main._brave_context_backfill([art], store.load_settings()) == 1
