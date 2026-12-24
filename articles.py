"""Full article text, downloaded when a story is opened and then kept.

A pool only holds what the feed or search result said about a story. Opening
one fetches the page itself, once: the text is stored by URL, so the next open
is a database read.

This is a table of its own rather than columns on `pool_articles`, because
pools are pruned and the same URL can sit in more than one of them.

What is stored is what the *page* gave us. The feed's snippet stays on the pool
row and is only ever used as a labelled stand-in, never saved here as if it
were the article.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timedelta
from typing import Any

import brave_news
import page_check
import paywall
import pool as pool_store
from config import console, get_settings
from settings_store import _get_connection

FULL = "full"
PREVIEW = "preview"
FAILED = "failed"

# A page yielding less than this is treated as a teaser. `min_body_chars` (180)
# answers a different question, whether there is enough to print at all, and a
# paywall's opening paragraph passes it easily.
FULL_MIN_CHARS = 600

_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="article")
_lock = threading.Lock()
_in_flight: dict[str, Future] = {}

# `fetched_via` for an excerpt from Brave. Never FULL, however long: it is the
# passages Brave picked, not the article.
BRAVE = "brave"
_BRAVE_WAIT = 15          # seconds a tap may wait for it, after the page's own
_BRAVE_SPACING = 1.1      # the endpoint allows about one request a second
_brave_turn = threading.Lock()


def init_db() -> None:
    """Create the article table. Safe to call repeatedly."""
    with _get_connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS article_texts (
                url TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                fetched_via TEXT NOT NULL DEFAULT '',
                fetched_at TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                http_status INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_article_texts_fetched_at
                ON article_texts(fetched_at);
            """
        )
        pool_store.add_missing_columns(conn, "article_texts", {
            "reason": "TEXT NOT NULL DEFAULT ''",
            "http_status": "INTEGER NOT NULL DEFAULT 0",
        })


def get_text(url: str) -> dict[str, Any] | None:
    """What was stored for a URL, or None if it was never fetched."""
    init_db()
    with _get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM article_texts WHERE url = ?", (url,)
        ).fetchone()
    return dict(row) if row else None


def _save(
    url: str, status: str, content: str, via: str, report: dict[str, Any]
) -> dict[str, Any]:
    """Store a fetch. A worse result never replaces a full article."""
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    with _get_connection() as conn:
        conn.execute(
            """
            INSERT INTO article_texts (
                url, status, content, fetched_via, fetched_at, reason, http_status
            ) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(url) DO UPDATE SET
                status = excluded.status,
                content = excluded.content,
                fetched_via = excluded.fetched_via,
                fetched_at = excluded.fetched_at,
                reason = excluded.reason,
                http_status = excluded.http_status
            WHERE article_texts.status != 'full' OR excluded.status = 'full'
            """,
            (
                url, status, content, via, now,
                "" if status == FULL else report.get("reason", ""),
                report.get("http_status", 0),
            ),
        )
    return get_text(url)


def _brave_text(title: str, url: str, have: int) -> str:
    """Brave's text for a page that would not give us its own, or "".

    Off unless `brave_context_enabled`, because each request costs money. The
    result has to beat what we have by `brave_context_min_gain`.
    """
    settings = get_settings()
    if not getattr(settings, "brave_context_enabled", False):
        return ""
    key = brave_news.api_key(settings)
    if not key:
        return ""
    with _brave_turn:
        started = time.monotonic()
        text = brave_news.context_text(
            title,
            url,
            max_tokens=settings.brave_context_tokens,
            country=settings.brave_country,
            search_lang=settings.brave_search_lang,
            key=key,
            timeout=10,
        )
        time.sleep(max(0, _BRAVE_SPACING - (time.monotonic() - started)))
    return text if len(text) >= have + settings.brave_context_min_gain else ""


def _fetch_and_save(url: str, title: str, limit: float) -> dict[str, Any]:
    """Runs on a worker thread, and finishes even if nobody is still waiting."""
    report: dict[str, Any] = {}
    try:
        text, via = paywall.fetch_best(
            url,
            min_chars=FULL_MIN_CHARS,
            deadline=time.monotonic() + limit,
            report=report,
        )
        if len(text) >= FULL_MIN_CHARS:
            status = FULL
        else:
            stored = get_text(url)
            if stored and stored["fetched_via"] == BRAVE:
                text, via = stored["content"], BRAVE     # already paid for
            elif excerpt := _brave_text(title, url, len(text)):
                text, via = excerpt, BRAVE
            status = PREVIEW if text else FAILED
        return _save(url, status, text, via or "", report)
    finally:
        with _lock:
            _in_flight.pop(url, None)


def _stored_or_fetch(
    url: str, title: str, retry: bool
) -> tuple[dict[str, Any] | None, bool]:
    """Returns (stored row or None, whether we gave up waiting)."""
    settings = get_settings()
    limit = max(1, settings.article_open_timeout)
    wait = limit + (
        _BRAVE_WAIT if getattr(settings, "brave_context_enabled", False) else 0
    )
    # The stored row is read under the lock: checked outside it, a fetch could
    # finish in between and be started a second time.
    with _lock:
        row = get_text(url)
        if row and (row["status"] == FULL or not retry):
            return row, False
        future = _in_flight.get(url)
        if future is None:
            future = _pool.submit(_fetch_and_save, url, title, limit)
            _in_flight[url] = future
    try:
        return future.result(timeout=wait), False
    except FutureTimeout:
        return row, True
    except Exception as exc:  # noqa: BLE001 - one bad page must not be a 500
        # Nothing was stored, so the next open tries again.
        console.print(f"  [yellow]⚠  could not open {url}: {exc}[/yellow]")
        return row, False


def open_article(article_id: int, *, retry: bool = False) -> dict[str, Any] | None:
    """One pool story with the best text available. None if there is no such story.

    `status` says what `content` is: the full article, a preview (a teaser from
    the page, an excerpt from Brave, or the feed's snippet), or failed with nothing to show. A stored
    result that is not full is only fetched again when `retry` is set, because
    an automatic retry would make every open of a blocked site slow. `reason`
    is one of `page_check`'s, or "" when it is full or nobody recorded one.
    """
    story = pool_store.get_article(article_id)
    if story is None:
        return None

    url = story["url"].strip()
    row, timed_out = None, False
    if url.lower().startswith(("http://", "https://")):
        row, timed_out = _stored_or_fetch(url, story["title"], retry)

    status = row["status"] if row else FAILED
    content = row["content"] if row else ""
    via = row["fetched_via"] if row else ""
    if status != FULL:
        if len(story["snippet"]) > len(content):
            content, via = story["snippet"], "snippet"
        status = PREVIEW if content else FAILED

    return {
        "id": story["id"],
        "title": story["title"],
        "url": story["url"],
        "source": story["source"],
        "section": story["section"],
        "published": story["published"],
        "published_ts": story["published_ts"],
        "status": status,
        "content": content,
        "fetched_via": via,
        "fetched_at": row["fetched_at"] if row else "",
        "timed_out": timed_out,
        "reason": page_check.TIMEOUT if timed_out else row["reason"] if row else "",
        "http_status": row["http_status"] if row else 0,
    }


def prune_texts(keep_days: int) -> int:
    """Drop text older than `keep_days`, except for kept stories. 0 keeps all."""
    if keep_days <= 0:
        return 0
    init_db()
    pool_store.init_db()
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%dT%H:%M:%S")
    with _get_connection() as conn:
        cur = conn.execute(
            """
            DELETE FROM article_texts
            WHERE fetched_at < ?
              AND url NOT IN (SELECT TRIM(url) FROM pool_articles WHERE pick = ?)
            """,
            (cutoff, pool_store.KEEP),
        )
    return cur.rowcount
