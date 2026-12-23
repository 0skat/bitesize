"""The candidate pool: screened headlines awaiting a human pick.

The expensive half of a run is fetching article bodies and summarising them,
and until now that happened to everything the title screen kept — eighty
articles to publish twenty-five. Curating between the two phases is both
cheaper and more controllable: only what you keep gets fetched and summarised.

A pool holds the screened headlines with no bodies and no summaries, so
building one costs two AI calls. `main.py --pool` writes one, the dashboard
picks through it, and `main.py --build` turns the keepers into an issue. A
build draws on every pool, not only the newest.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from settings_store import _get_connection

# Pick states. Undecided is distinct from skipped so the dashboard can show
# how much of a pool has actually been reviewed.
UNDECIDED = 0
KEEP = 1
SKIP = -1

_PICKS = {"keep": KEEP, "skip": SKIP, "undecided": UNDECIDED}


def pick_name(value: int) -> str:
    return "keep" if value == KEEP else "skip" if value == SKIP else "undecided"


def pick_value(name: str) -> int:
    if name not in _PICKS:
        raise ValueError(f"pick must be one of {sorted(_PICKS)}, got {name!r}")
    return _PICKS[name]


def init_db() -> None:
    """Create the pool tables. Safe to call repeatedly."""
    with _get_connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pools (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                candidate_count INTEGER NOT NULL DEFAULT 0,
                built_issue_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS pool_articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pool_id INTEGER NOT NULL
                    REFERENCES pools(id) ON DELETE CASCADE,
                section TEXT NOT NULL DEFAULT '',
                position INTEGER NOT NULL DEFAULT 0,
                pick INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                published TEXT NOT NULL DEFAULT '',
                rss_snippet TEXT NOT NULL DEFAULT '',
                prefilter_score INTEGER NOT NULL DEFAULT 0,
                published_ts INTEGER NOT NULL DEFAULT 0,
                via TEXT NOT NULL DEFAULT '',
                image_url TEXT NOT NULL DEFAULT '',
                extra_snippets TEXT NOT NULL DEFAULT '[]',
                published_issue_id INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_pool_articles_pool
                ON pool_articles(pool_id);
            """
        )
        if "published_issue_id" in add_missing_columns(
            conn, "pool_articles", _ADDED_COLUMNS
        ):
            _mark_already_published(conn)


# Added after the first release, so a database from before them needs an ALTER.
_ADDED_COLUMNS = {
    "published_ts": "INTEGER NOT NULL DEFAULT 0",
    "via": "TEXT NOT NULL DEFAULT ''",
    "image_url": "TEXT NOT NULL DEFAULT ''",
    "extra_snippets": "TEXT NOT NULL DEFAULT '[]'",
    # The book a story went into, 0 for none, -1 when the book was written but
    # could not be recorded.
    "published_issue_id": "INTEGER NOT NULL DEFAULT 0",
}


def add_missing_columns(
    conn: sqlite3.Connection, table: str, columns: dict[str, str]
) -> set[str]:
    """Add whichever of `columns` a table lacks. Returns the ones added."""
    have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    added = set()
    for name, spec in columns.items():
        if name in have:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
            added.add(name)
        except sqlite3.OperationalError as exc:
            # The dashboard and the morning timer can both get here first.
            if "duplicate column" not in str(exc):
                raise
    return added


def _mark_already_published(conn: sqlite3.Connection) -> None:
    """Books made before stories were marked: recover it from stored issues."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'issue_articles'"
    ).fetchone():
        return
    conn.execute(
        """
        UPDATE pool_articles SET published_issue_id = COALESCE((
            SELECT MAX(i.issue_id) FROM issue_articles i
            WHERE TRIM(i.url) = TRIM(pool_articles.url)
        ), 0)
        WHERE pick = 1 AND TRIM(url) != ''
        """
    )


def record_pool(candidates: list[dict]) -> int:
    """Store screened headlines as a new pool. Returns its id.

    Candidates arrive ranked, and that order is preserved so the dashboard can
    present the strongest first without re-sorting.
    """
    init_db()
    created = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    with _get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO pools (created_at, candidate_count) VALUES (?, ?)",
            (created, len(candidates)),
        )
        pool_id = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO pool_articles (
                pool_id, section, position, title, url, source, published,
                rss_snippet, prefilter_score, published_ts, via, image_url,
                extra_snippets
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    pool_id,
                    str(art.get("category") or ""),
                    position,
                    str(art.get("title") or ""),
                    str(art.get("url") or ""),
                    str(art.get("source") or ""),
                    str(art.get("published") or ""),
                    str(
                        art.get("preview")
                        or art.get("rss_snippet")
                        or art.get("content")
                        or ""
                    ),
                    int(art.get("prefilter_score") or 0),
                    int(art.get("published_ts") or 0),
                    str(art.get("via") or ""),
                    str(art.get("image_url") or ""),
                    json.dumps(art.get("extra_snippets") or [], ensure_ascii=False),
                )
                for position, art in enumerate(candidates)
            ],
        )
        # Hidden means hidden: a story still in its feed tomorrow must not come
        # back, not even once the pool it was hidden in has been pruned.
        conn.execute(
            """
            UPDATE pool_articles SET pick = ?
            WHERE pool_id = ? AND TRIM(url) != '' AND TRIM(url) IN (
                SELECT TRIM(url) FROM pool_articles WHERE pick = ? AND pool_id != ?
            )
            """,
            (SKIP, pool_id, SKIP, pool_id),
        )
    return pool_id


def latest_pool_id() -> int | None:
    init_db()
    with _get_connection() as conn:
        row = conn.execute("SELECT id FROM pools ORDER BY id DESC LIMIT 1").fetchone()
    return int(row["id"]) if row else None


def list_pools(limit: int = 20) -> list[dict[str, Any]]:
    """Newest pools first, with live pick tallies."""
    init_db()
    with _get_connection() as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.created_at, p.candidate_count, p.built_issue_id,
                   COUNT(a.id) AS stored,
                   SUM(CASE WHEN a.pick = 1 THEN 1 ELSE 0 END) AS kept,
                   SUM(CASE WHEN a.pick = -1 THEN 1 ELSE 0 END) AS skipped
            FROM pools p
            LEFT JOIN pool_articles a ON a.pool_id = p.id
            GROUP BY p.id
            ORDER BY p.id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    out = []
    for r in rows:
        stored = r["stored"] or 0
        kept = r["kept"] or 0
        skipped = r["skipped"] or 0
        out.append(
            {
                "id": r["id"],
                "created_at": r["created_at"],
                "stored": stored,
                "kept": kept,
                "skipped": skipped,
                "undecided": stored - kept - skipped,
                "built_issue_id": r["built_issue_id"],
            }
        )
    return out


def _clip(text: str, limit: int = 400) -> str:
    """Card-sized text, cut between words."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.") + "…"


def row_to_card(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "section": row["section"],
        "title": row["title"],
        "url": row["url"],
        "source": row["source"],
        "published": row["published"],
        "published_ts": row["published_ts"],
        "via": row["via"],
        "image_url": row["image_url"],
        "snippet": _clip(row["rss_snippet"]),
        "prefilter_score": row["prefilter_score"],
        "pick": pick_name(row["pick"]),
    }


def load_pool(pool_id: int) -> dict[str, Any] | None:
    """One pool as a ranked card list, for picking."""
    init_db()
    with _get_connection() as conn:
        pool = conn.execute(
            "SELECT id, created_at, candidate_count, built_issue_id "
            "FROM pools WHERE id = ?",
            (int(pool_id),),
        ).fetchone()
        if pool is None:
            return None
        rows = conn.execute(
            "SELECT * FROM pool_articles WHERE pool_id = ? ORDER BY position",
            (int(pool_id),),
        ).fetchall()

    cards = [row_to_card(r) for r in rows]
    return {
        "id": pool["id"],
        "created_at": pool["created_at"],
        "built_issue_id": pool["built_issue_id"],
        "stored": len(cards),
        "kept": sum(1 for c in cards if c["pick"] == "keep"),
        "skipped": sum(1 for c in cards if c["pick"] == "skip"),
        "undecided": sum(1 for c in cards if c["pick"] == "undecided"),
        "sections": sorted({c["section"] for c in cards if c["section"]}),
        "articles": cards,
    }


def get_article(article_id: int) -> dict[str, Any] | None:
    """One pool story by id, with every snippet rather than a card's worth."""
    init_db()
    with _get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM pool_articles WHERE id = ?", (int(article_id),)
        ).fetchone()
    if row is None:
        return None
    return {
        **row_to_card(row),
        "snippet": "\n".join([row["rss_snippet"], *json.loads(row["extra_snippets"])]).strip(),
    }


def set_picks(article_ids: list[int], pick: str) -> int:
    """Mark cards keep / skip / undecided. Returns rows changed."""
    value = pick_value(pick)
    if not article_ids:
        return 0
    init_db()
    marks = ",".join("?" for _ in article_ids)
    with _get_connection() as conn:
        cur = conn.execute(
            f"UPDATE pool_articles SET pick = ? WHERE id IN ({marks})",
            [value, *(int(i) for i in article_ids)],
        )
        return cur.rowcount


def row_to_article(row: sqlite3.Row) -> dict[str, Any]:
    """A stored story as an article dict the pipeline can carry forward.

    `content` is seeded with the RSS snippet so an article whose body fetch
    fails still has the text the feed gave us, exactly as the normal path does.
    """
    text = " ".join([row["rss_snippet"], *json.loads(row["extra_snippets"])]).strip()
    return {
        "pool_article_id": row["id"],
        "pool_id": row["pool_id"],
        "title": row["title"],
        "url": row["url"],
        "source": row["source"],
        "published": row["published"],
        "category": row["section"],
        "content": text,
        "rss_snippet": text,
        "prefilter_score": row["prefilter_score"],
        "published_ts": row["published_ts"],
        "via": row["via"],
        "image_url": row["image_url"],
    }


def picked_articles(
    pool_id: int, *, include_published: bool = False
) -> list[dict[str, Any]]:
    """One pool's kept stories, without those already in a book.

    A story counts as published when any copy of its URL is, because the copy
    offered by a later pool carries no mark of its own.
    """
    init_db()
    unpublished = "" if include_published else """
        AND published_issue_id = 0
        AND (TRIM(url) = '' OR TRIM(url) NOT IN (
            SELECT TRIM(url) FROM pool_articles WHERE published_issue_id != 0
        ))
    """
    with _get_connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM pool_articles WHERE pool_id = ? AND pick = ? {unpublished} "
            "ORDER BY position",
            (int(pool_id), KEEP),
        ).fetchall()
    return [row_to_article(r) for r in rows]


def mark_published(article_ids: list[int], issue_id: int) -> None:
    """Record that stories went into a book, so the next one leaves them out."""
    init_db()
    with _get_connection() as conn:
        conn.executemany(
            "UPDATE pool_articles SET published_issue_id = ? WHERE id = ?",
            [(int(issue_id) or -1, int(i)) for i in article_ids],
        )


def mark_built(pool_id: int, issue_id: int) -> None:
    """Record which issue a pool produced."""
    init_db()
    with _get_connection() as conn:
        conn.execute(
            "UPDATE pools SET built_issue_id = ? WHERE id = ?",
            (int(issue_id), int(pool_id)),
        )


def delete_pool(pool_id: int) -> bool:
    init_db()
    with _get_connection() as conn:
        conn.execute("DELETE FROM pool_articles WHERE pool_id = ?", (int(pool_id),))
        cur = conn.execute("DELETE FROM pools WHERE id = ?", (int(pool_id),))
        return cur.rowcount > 0


def prune_pools(keep: int) -> int:
    """Drop all but the newest `keep` pools. 0 keeps everything.

    A saved story outlives its pool: the rest of the pool goes, and the pool
    itself goes once nothing in it is saved. Returns how many pools went.
    """
    if keep <= 0:
        return 0
    init_db()
    with _get_connection() as conn:
        stale = "SELECT id FROM pools ORDER BY id DESC LIMIT -1 OFFSET ?"
        conn.execute(
            f"DELETE FROM pool_articles WHERE pick != ? AND pool_id IN ({stale})",
            (KEEP, int(keep)),
        )
        cur = conn.execute(
            f"DELETE FROM pools WHERE id IN ({stale}) "
            "AND id NOT IN (SELECT pool_id FROM pool_articles)",
            (int(keep),),
        )
        return cur.rowcount
