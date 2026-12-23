"""The news feed: every stored pool read as one list of stories.

A pool is one morning's fetch. The feed is all of them, newest day first, with
each URL shown once however many pools offered it.

Saving and hiding are the pool's own keep and skip, so picks made before the
feed existed carry over and a build still finds what was saved. A story stays
on the day it first appeared: being offered again tomorrow is not news.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pool as pool_store
from settings_store import _get_connection

VIEWS = ("all", "unread", "saved", "hidden")
_VIEW_SQL = {
    "all": "state != -1",
    "unread": "state != -1 AND is_read = 0",
    "saved": "state = 1",
    "hidden": "state = -1",
}

# One row per story. `key` is the URL, or the row itself when there is none.
# `state` comes from the newest copy anyone decided on.
_STORIES = """
    WITH copies AS (
        SELECT id, pick, published_issue_id,
               CASE WHEN TRIM(url) = '' THEN 'row:' || id ELSE TRIM(url) END AS key
        FROM pool_articles
    ), grouped AS (
        SELECT key, MIN(id) AS first_id,
               MAX(CASE WHEN pick != 0 THEN id END) AS decided_id,
               MAX(published_issue_id != 0) AS in_book
        FROM copies GROUP BY key
    ), stories AS (
        SELECT a.*, p.created_at,
               COALESCE(d.pick, 0) AS state,
               r.url IS NOT NULL AS is_read,
               g.in_book
        FROM grouped g
        JOIN pool_articles a ON a.id = g.first_id
        JOIN pools p ON p.id = a.pool_id
        LEFT JOIN pool_articles d ON d.id = g.decided_id
        LEFT JOIN read_urls r ON r.url = g.key
    )
"""


def init_db() -> None:
    """Create the read-marker table. Safe to call repeatedly."""
    pool_store.init_db()
    with _get_connection() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS read_urls ("
            "url TEXT PRIMARY KEY, read_at TEXT NOT NULL)"
        )


def _parse_cursor(cursor: str) -> tuple[int, int, int]:
    try:
        pool_id, position, article_id = (int(part) for part in cursor.split("."))
    except ValueError:
        raise ValueError("bad cursor") from None
    return pool_id, position, article_id


def _to_story(row) -> dict[str, Any]:
    return {
        **pool_store.row_to_card(row),
        "pick": pool_store.pick_name(row["state"]),
        "read": bool(row["is_read"]),
        "in_book": bool(row["in_book"]),
        "day": row["created_at"][:10],
    }


def load_feed(
    *, view: str = "all", section: str = "", cursor: str = "", limit: int = 30
) -> dict[str, Any]:
    """One page of stories. Pass `next_cursor` back for the one after.

    The cursor names the last story shown rather than counting rows, so hiding
    a story mid-scroll cannot make the next page skip one.
    """
    if view not in VIEWS:
        raise ValueError(f"view must be one of {list(VIEWS)}, got {view!r}")
    init_db()
    where, params = [_VIEW_SQL[view]], []
    if section:
        where.append("section = ?")
        params.append(section)
    if cursor:
        pool_id, position, article_id = _parse_cursor(cursor)
        where.append("(-pool_id, position, id) > (?, ?, ?)")
        params += [-pool_id, position, article_id]

    with _get_connection() as conn:
        first_run = not conn.execute("SELECT 1 FROM pool_articles LIMIT 1").fetchone()
        rows = conn.execute(
            f"{_STORIES} SELECT * FROM stories WHERE {' AND '.join(where)} "
            "ORDER BY pool_id DESC, position, id LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
        sections = [
            {"name": r["section"], "count": r["n"]}
            for r in conn.execute(
                f"{_STORIES} SELECT section, COUNT(*) AS n FROM stories "
                f"WHERE section != '' AND {_VIEW_SQL[view]} "
                "GROUP BY section ORDER BY section"
            )
        ]

    page = rows[:limit]
    last = page[-1] if len(rows) > limit else None
    return {
        "stories": [_to_story(r) for r in page],
        "next_cursor": (
            f"{last['pool_id']}.{last['position']}.{last['id']}" if last else ""
        ),
        "sections": sections,
        "first_run": first_run,
        # Days are in this machine's time, so the browser needs its idea of today.
        "today": datetime.now().strftime("%Y-%m-%d"),
    }


def set_state(article_id: int, pick: str) -> bool:
    """Save ("keep"), hide ("skip") or reset ("undecided") a story.

    Hiding covers every copy. Saving marks one and clears the rest, or a story
    offered in two pools would be built into both of their books.
    """
    value = pool_store.pick_value(pick)
    init_db()
    with _get_connection() as conn:
        row = conn.execute(
            "SELECT id, TRIM(url) AS url FROM pool_articles WHERE id = ?",
            (int(article_id),),
        ).fetchone()
        if row is None:
            return False
        if row["url"]:
            others = value if value == pool_store.SKIP else pool_store.UNDECIDED
            conn.execute(
                "UPDATE pool_articles SET pick = ? WHERE TRIM(url) = ?",
                (others, row["url"]),
            )
        conn.execute(
            "UPDATE pool_articles SET pick = ? WHERE id = ?", (value, row["id"])
        )
    return True


def saved_articles(*, include_published: bool = False) -> list[dict[str, Any]]:
    """Every saved story, from every pool, as articles ready to build.

    Stories already in a book are left out unless asked for.
    """
    init_db()
    unpublished = "" if include_published else "AND NOT in_book"
    with _get_connection() as conn:
        rows = conn.execute(
            f"{_STORIES} SELECT * FROM stories WHERE state = 1 {unpublished} "
            "ORDER BY pool_id DESC, position, id"
        ).fetchall()
    return [pool_store.row_to_article(r) for r in rows]


def saved_counts() -> dict[str, int]:
    """How many saved stories the next book would hold, and how many had theirs."""
    init_db()
    with _get_connection() as conn:
        row = conn.execute(
            f"{_STORIES} SELECT COUNT(*) AS saved, COALESCE(SUM(in_book), 0) AS published "
            "FROM stories WHERE state = 1"
        ).fetchone()
    return {"waiting": row["saved"] - row["published"], "published": row["published"]}


def mark_read(article_id: int) -> None:
    """Remember that a story was opened. By URL, so it holds in later pools."""
    init_db()
    with _get_connection() as conn:
        conn.execute(
            """
            INSERT INTO read_urls (url, read_at)
            SELECT CASE WHEN TRIM(url) = '' THEN 'row:' || id ELSE TRIM(url) END, ?
            FROM pool_articles WHERE id = ?
            ON CONFLICT(url) DO NOTHING
            """,
            (datetime.now().strftime("%Y-%m-%dT%H:%M:%S"), int(article_id)),
        )
