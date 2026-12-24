#!/usr/bin/env python3
"""How many Brave results open as full articles, and why the others do not.

Searches with your configured queries, opens each result once the way the
reader does, and prints a summary that is safe to paste: publishers and
counts, never the key.

Run it where BiteSIze runs (the Raspberry Pi), because sites treat different
connections differently. Works on a temporary copy of the database, so nothing
is stored in the live one. No AI calls.

    .venv/bin/python scripts/brave-fulltext.py                # up to 100 stories
    .venv/bin/python scripts/brave-fulltext.py Tech World     # just these sections
    .venv/bin/python scripts/brave-fulltext.py --context      # also ask Brave for its copy
    .venv/bin/python scripts/brave-fulltext.py --again FILE   # the same stories again

Each section costs one Brave search ($0.005). --context costs the same again
for every story that did not open. --again searches nothing.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import zip_longest
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import articles  # noqa: E402
import brave_news  # noqa: E402
import feed  # noqa: E402
import page_check  # noqa: E402
import paywall  # noqa: E402
import settings_store as store  # noqa: E402
from config import OUTPUT_DIR, load_env  # noqa: E402

PRICE = 5 / 1000


def use_a_copy(folder: str) -> None:
    """Point every module at a throwaway copy of the live database."""
    copy = Path(folder) / "copy.db"
    if Path(store.DB_PATH).exists():
        live = sqlite3.connect(f"file:{store.DB_PATH}?mode=ro", uri=True)
        with sqlite3.connect(copy) as target:
            live.backup(target)
        target.close()
        live.close()
    store.DB_PATH = copy


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "?").removeprefix("www.")


def sample(sections: dict[str, list[dict]], limit: int) -> list[dict]:
    """Up to `limit` stories, taking turns between sections, each URL once."""
    picked: dict[str, dict] = {}
    for turn in zip_longest(*sections.values()):
        for art in turn:
            if art and len(picked) < limit:
                picked.setdefault(art["url"], {
                    "url": art["url"], "title": art["title"],
                    "section": art.get("category", ""),
                })
    return list(picked.values())


def open_story(story: dict, seconds: float) -> dict:
    """One request, read the way the reader reads it."""
    need = articles.FULL_MIN_CHARS
    report: dict = {}
    started = time.monotonic()
    raw = feed._download_within(story["url"], seconds, report)
    took = time.monotonic() - started
    text = paywall._extract_text(raw) if raw else ""
    full = len(text) >= need or bool(raw and page_check.is_whole(raw, text))
    if raw and not full:
        report["reason"] = page_check.reason_for_page(raw, text)
    return {
        **story,
        "host": host_of(story["url"]),
        "http_status": report.get("http_status", 0),
        "reason": report.get("reason") or "",
        "full": full,
        "chars": len(text),
        "marked_paid": page_check.marked_paid(raw or b""),
        "seconds": round(took, 1),
    }


def open_all(stories: list[dict], seconds: float) -> list[dict]:
    """Several publishers at once, but never two requests to the same one."""
    by_host = defaultdict(list)
    for story in stories:
        by_host[host_of(story["url"])].append(story)
    with ThreadPoolExecutor(max_workers=6) as workers:
        groups = workers.map(
            lambda group: [open_story(s, seconds) for s in group], by_host.values()
        )
        return [result for group in groups for result in group]


def ask_brave(results: list[dict], settings, key: str) -> None:
    """Record how much text Brave holds for each story that did not open."""
    for r in (r for r in results if not r["full"]):
        r["brave_chars"] = len(brave_news.context_text(
            r["title"], r["url"],
            max_tokens=settings.brave_context_tokens,
            country=settings.brave_country,
            search_lang=settings.brave_search_lang,
            key=key,
        ))
        time.sleep(1.1)   # the endpoint is rate limited per second


def share(part: int, whole: int) -> str:
    return f"{part}/{whole} ({round(100 * part / whole)}%)" if whole else "0/0"


def summary(results: list[dict]) -> str:
    total = len(results)
    failed = [r for r in results if not r["full"]]
    lines = [
        f"## Brave full-text check, {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"- Full article: {share(total - len(failed), total)}",
        f"- Long enough, but the publisher marks it as paid: "
        f"{sum(r['full'] and r['marked_paid'] for r in results)}",
        f"- Seconds per story: median {median(r['seconds'] for r in results)}, "
        f"slowest {max(r['seconds'] for r in results)}",
    ]
    asked = [r for r in failed if "brave_chars" in r]
    if asked:
        lines.append(
            "- Brave has at least 600 characters for "
            + share(sum(r["brave_chars"] >= articles.FULL_MIN_CHARS for r in asked), len(asked))
            + " of the rest"
        )
        readable = total - len(failed) + sum(
            r["brave_chars"] >= articles.FULL_MIN_CHARS for r in asked)
        lines.append(f"- Readable in the app with brave_context_enabled: "
                     f"{share(readable, total)}")
    lines += ["", "| Why not | Stories |", "|---|---:|"]
    lines += [f"| {why} | {n} |"
              for why, n in Counter(why_not(r) for r in failed).most_common()]

    by_host = defaultdict(list)
    for r in results:
        by_host[r["host"]].append(r)
    worst_first = sorted(
        by_host.items(), key=lambda kv: (-sum(not r["full"] for r in kv[1]), kv[0]))
    lines += ["", "| Publisher | Opened | Full | Why not |", "|---|---:|---:|---|"]
    for host, rows in worst_first:
        whys = Counter(why_not(r) for r in rows if not r["full"])
        lines.append(
            f"| {host} | {len(rows)} | {sum(r['full'] for r in rows)} | "
            + ", ".join(f"{w} {n}" for w, n in whys.most_common()) + " |")
    return "\n".join(lines)


def why_not(result: dict) -> str:
    status = result["http_status"]
    return result["reason"] + (f" {status}" if status >= 400 else "")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sections", nargs="*", help="limit to these sections")
    ap.add_argument("--limit", type=int, default=100, help="most stories to open")
    ap.add_argument("--context", action="store_true",
                    help="ask Brave for the text of stories that did not open")
    ap.add_argument("--again", type=Path, metavar="FILE",
                    help="reopen the stories from an earlier result file")
    args = ap.parse_args()

    load_env()
    with tempfile.TemporaryDirectory() as folder:
        use_a_copy(folder)
        return run(args, store.load_settings())


def run(args, settings) -> int:
    key = brave_news.api_key(settings)
    if not key and (args.context or not args.again):
        print("No Brave API key here. Run this on the machine that has it.",
              file=sys.stderr)
        return 1

    if args.again:
        stories = [{k: r[k] for k in ("url", "title", "section")}
                   for r in json.loads(args.again.read_text(encoding="utf-8"))]
    else:
        queries = brave_news.parse_queries(settings.brave_queries)
        wanted = {s.lower() for s in args.sections}
        if wanted:
            queries = {k: v for k, v in queries.items() if k.lower() in wanted}
        if not queries:
            print("No matching queries. Set brave_queries in Settings.", file=sys.stderr)
            return 1
        print(f"Searching {len(queries)} section(s), about ${len(queries) * PRICE:.2f}…")
        stories = sample(brave_news.fetch_sections(
            queries,
            count=settings.brave_count,
            freshness=settings.brave_freshness,
            country=settings.brave_country,
            search_lang=settings.brave_search_lang,
            key=key,
        ), args.limit)
    if not stories:
        print("Brave returned no stories.", file=sys.stderr)
        return 1

    print(f"Opening {len(stories)} stories…")
    results = open_all(stories, settings.article_open_timeout)
    if args.context:
        missing = sum(not r["full"] for r in results)
        print(f"Asking Brave about {missing}, about ${missing * PRICE:.2f}…")
        ask_brave(results, settings, key)

    out = OUTPUT_DIR / "logs" / f"brave-fulltext-{datetime.now():%Y%m%d-%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"\n{summary(results)}\n\nDetails, for --again: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
