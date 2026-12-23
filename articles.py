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
                fetched_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_article_texts_fetched_at
                ON article_texts(fetched_at);
            """
        )


def get_text(url: str) -> dict[str, Any] | None:
    """What was stored for a URL, or None if it was never fetched."""
    init_db()
    with _get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM article_texts WHERE url = ?", (url,)
        ).fetchone()
    return dict(row) if row else None


def _save(url: str, status: str, content: str, via: str) -> dict[str, Any]:
    """Store a fetch. A worse result never replaces a full article."""
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    with _get_connection() as conn:
        conn.execute(
            """
            INSERT INTO article_texts (url, status, content, fetched_via, fetched_at)
            VALUES (?,?,?,?,?)
            ON CONFLICT(url) DO UPDATE SET
                status = excluded.status,
                content = excluded.content,
                fetched_via = excluded.fetched_via,
                fetched_at = excluded.fetched_at
            WHERE article_texts.status != 'full' OR excluded.status = 'full'
            """,
            (url, status, content, via, now),
        )
    return get_text(url)


def _fetch_and_save(url: str, limit: float) -> dict[str, Any]:
    """Runs on a worker thread, and finishes even if nobody is still waiting."""
    try:
        text, via = paywall.fetch_best(
            url, min_chars=FULL_MIN_CHARS, deadline=time.monotonic() + limit
        )
        if len(text) >= FULL_MIN_CHARS:
            status = FULL
        else:
            status = PREVIEW if text else FAILED
        return _save(url, status, text, via or "")
    finally:
        with _lock:
            _in_flight.pop(url, None)


def _stored_or_fetch(url: str, retry: bool) -> tuple[dict[str, Any] | None, bool]:
    """Returns (stored row or None, whether we gave up waiting)."""
    limit = max(1, get_settings().article_open_timeout)
    # The stored row is read under the lock: checked outside it, a fetch could
    # finish in between and be started a second time.
    with _lock:
        row = get_text(url)
        if row and (row["status"] == FULL or not retry):
            return row, False
        future = _in_flight.get(url)
        if future is None:
            future = _pool.submit(_fetch_and_save, url, limit)
            _in_flight[url] = future
    try:
        return future.result(timeout=limit), False
    except FutureTimeout:
        return row, True
    except Exception as exc:  # noqa: BLE001 - one bad page must not be a 500
        # Nothing was stored, so the next open tries again.
        console.print(f"  [yellow]⚠  could not open {url}: {exc}[/yellow]")
        return row, False


def open_article(article_id: int, *, retry: bool = False) -> dict[str, Any] | None:
    """One pool story with the best text available. None if there is no such story.

    `status` says what `content` is: the full article, a preview (a teaser from
    the page, or the feed's snippet), or failed with nothing to show. A stored
    result that is not full is only fetched again when `retry` is set, because
    an automatic retry would make every open of a blocked site slow.
    """
    story = pool_store.get_article(article_id)
    if story is None:
        return None

    url = story["url"].strip()
    row, timed_out = None, False
    if url.lower().startswith(("http://", "https://")):
        row, timed_out = _stored_or_fetch(url, retry)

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
