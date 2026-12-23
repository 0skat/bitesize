#!/usr/bin/env python3
"""
BiteSIze — AI-powered personal news digest for Kindle.

Usage:
    python3 main.py

Interactively select categories and sources, then fetches RSS feeds,
filters ads and generates AI summaries via Gemini CLI, and produces
a Kindle-friendly EPUB in the ./output/ folder.
"""

import argparse
import sys
from pathlib import Path
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn

from ai_locale import epub_label, format_digest_timestamp
from config import console, get_settings, load_env, OUTPUT_DIR
from feed import (
    dedupe_articles,
    fetch_article_content,
    fetch_feed,
    filter_by_age,
    filter_headline_only,
)
from paywall import log_summary, reset_stats
from gemini import (
    article_relevance,
    generate_global_cover,
    generate_section_cover,
    prefilter_by_title,
    process_articles,
)
from magazine_layers import article_rank_sort_key
from epub import generate_epub
from books import copy_to_icloud_books
import issues
import articles as article_store
import pool as pool_store
import seen
import stories as story_store
import brave_news
from kindle import send_to_kindle
from gmail import get_gmail_threads
from gmail_processor import process_email_threads, generate_inbox_cover
from calendar_fetch import get_calendar_events
from calendar_processor import format_calendar_section, generate_calendar_cover
import settings_store
from sources_selection import build_selected_sources, sources_config_from_settings
from ui import select_integrations

_CUSTOM_COVER_SECTIONS = {"Inbox", "Calendar"}


def _overflow_section_name() -> str:
    return epub_label("overflow_section")


def _log_headline_drops(dropped: list[dict]) -> None:
    if not dropped:
        return
    by_source = Counter(art["source"] for art in dropped)
    console.print(
        f"  [dim]✗  dropped {len(dropped)} headline-only "
        f"(no body text or summary):[/dim]"
    )
    for source, count in by_source.most_common():
        console.print(f"  [dim]   · {source}: {count}[/dim]")


def _log_dedupe(dropped: list[dict]) -> None:
    if not dropped:
        return
    by_source = Counter(art.get("source", "?") for art in dropped)
    console.print(f"  [dim]✗  dropped {len(dropped)} duplicate(s):[/dim]")
    for source, count in by_source.most_common(5):
        console.print(f"  [dim]   · {source}: {count}[/dim]")


# A threshold set too high would otherwise produce an empty book; keep this
# many top-scored stories so the run still yields something to calibrate on.
_MIN_FLOOR_ARTICLES = 5


def _apply_interest_filter(
    articles: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Drop stories below min_keep_score, then fill max_articles_per_issue.

    Returns (kept, overflow). Overflow is what cleared the score threshold but
    lost its slot to the cap; the caller may publish it as a trailing section.
    """
    settings = get_settings()
    threshold = settings.min_keep_score
    cap = settings.max_articles_per_issue
    per_section = settings.min_section_stories

    if threshold <= 0 and cap <= 0 and per_section <= 0:
        return articles, []

    # A global threshold is the real reason sections vanish from the issue, not
    # the cap: whole interest areas score below it every day. Each section's
    # best few are admitted regardless so that balancing has something to work
    # with. They still compete for slots on score once they are in.
    spared: set[int] = set()
    if per_section > 0:
        by_section: dict[str, list[dict]] = {}
        for art in articles:
            by_section.setdefault(art.get("category", ""), []).append(art)
        for arts in by_section.values():
            arts.sort(key=article_rank_sort_key)
            for art in arts[:per_section]:
                spared.add(id(art))

    kept = articles
    if threshold > 0:
        kept = [
            art for art in articles
            if article_relevance(art) >= threshold or id(art) in spared
        ]
        rescued = sum(
            1 for art in kept
            if article_relevance(art) < threshold and id(art) in spared
        )
        if rescued:
            console.print(
                f"  [dim]+  {rescued} admitted by min_section_stories="
                f"{per_section} (below {threshold})[/dim]"
            )
        dropped = len(articles) - len(kept)
        if not kept and articles:
            kept = sorted(articles, key=article_rank_sort_key)[:_MIN_FLOOR_ARTICLES]
            console.print(
                f"  [yellow]⚠  nothing scored ≥ {threshold} — keeping the top "
                f"{len(kept)} so the issue is not empty. Lower min_keep_score.[/yellow]"
            )
        elif dropped:
            console.print(
                f"  [dim]✗  dropped {dropped} below min_keep_score={threshold}[/dim]"
            )

    overflow: list[dict] = []
    if cap > 0 and len(kept) > cap:
        over = len(kept) - cap
        if settings.balance_sections:
            kept, overflow = _balanced_take(kept, cap)
            console.print(
                f"  [dim]✂  balanced to {cap} stories across "
                f"{len({a.get('category') for a in kept})} sections "
                f"({over} to overflow)[/dim]"
            )
        else:
            ranked = sorted(kept, key=article_rank_sort_key)
            kept, overflow = ranked[:cap], ranked[cap:]
            console.print(f"  [dim]✂  capped to {cap} stories (trimmed {over})[/dim]")

    return kept, overflow


def _balanced_take(articles: list[dict], cap: int) -> tuple[list[dict], list[dict]]:
    """Fill `cap` round-robin across sections. Returns (kept, overflow).

    Taking the highest absolute scores hands the issue to whichever sections
    score well every day — AI opinion and match reports beat a seed-starting
    guide every time — so narrower interests never make the book. Sections are
    visited best-first by their own lead story, then cycled, so every section's
    lead is in before any section's second story.

    This is a stronger rule than the title screen's tie-break, which only
    interleaves at equal scores. Here a section with a lower top score still
    gets a slot.
    """
    by_section: dict[str, list[dict]] = {}
    for art in articles:
        by_section.setdefault(art.get("category", ""), []).append(art)
    for arts in by_section.values():
        arts.sort(key=article_rank_sort_key)

    order = sorted(by_section, key=lambda sec: article_rank_sort_key(by_section[sec][0]))

    kept: list[dict] = []
    depth = 0
    while len(kept) < cap:
        took = False
        for sec in order:
            if depth < len(by_section[sec]):
                kept.append(by_section[sec][depth])
                took = True
                if len(kept) >= cap:
                    break
        if not took:
            break
        depth += 1

    chosen = {id(a) for a in kept}
    overflow = sorted(
        (a for a in articles if id(a) not in chosen), key=article_rank_sort_key
    )
    return kept, overflow


def _prune_old_issues(keep: int) -> None:
    """Keep only the newest `keep` EPUBs in OUTPUT_DIR. 0 keeps everything."""
    if keep <= 0 or not OUTPUT_DIR.is_dir():
        return
    issues = sorted(
        OUTPUT_DIR.glob("*.epub"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    for stale in issues[keep:]:
        try:
            stale.unlink()
            console.print(f"  [dim]🗑  pruned {stale.name}[/dim]")
        except OSError as e:
            console.print(f"  [yellow]⚠  could not prune {stale.name}: {e}[/yellow]")


def assemble_and_deliver(
    processed_sections: dict[str, list],
    inbox_articles: list[dict],
    calendar_articles: list[dict],
    settings,
    *,
    no_kindle: bool = False,
    no_books: bool = False,
) -> tuple[Path, int] | None:
    """Phase three: covers, EPUB, record the issue, then deliver.

    Shared by the unattended run and a build from a hand-picked pool, so both
    produce an identical book and both get recorded for later review.
    Returns (path, issue id), or None when there is nothing to publish.
    """
    if not any(processed_sections.values()):
        console.print("[yellow]Nothing to publish — no sections have articles.[/yellow]")
        return None

    # ── 4. Generate section covers ────────────────────────────────────────────
    console.print()
    console.print("[cyan]📰  Generating section covers…[/cyan]")

    section_covers: dict[str, dict] = {}
    for cat, articles in processed_sections.items():
        if cat in _CUSTOM_COVER_SECTIONS or not articles:
            continue
        with console.status(f"  {cat}…"):
            section_covers[cat] = generate_section_cover(cat, articles)
        status = "✓" if section_covers[cat] else "⚠ fallback"
        console.print(f"  [green]{status}[/green]  {cat}")

    if inbox_articles:
        with console.status("  Inbox…"):
            section_covers["Inbox"] = generate_inbox_cover(inbox_articles)
        status = "✓" if section_covers.get("Inbox") else "⚠ fallback"
        console.print(f"  [green]{status}[/green]  Inbox")

    if calendar_articles:
        with console.status("  Calendar…"):
            section_covers["Calendar"] = generate_calendar_cover(calendar_articles)
        status = "✓" if section_covers.get("Calendar") else "⚠ fallback"
        console.print(f"  [green]{status}[/green]  Calendar")

    # ── 5. Generate global cover ──────────────────────────────────────────────
    with console.status("  Global cover…"):
        global_cover = generate_global_cover(section_covers)
    console.print(
        f"  [green]{'✓' if global_cover else '⚠ fallback'}[/green]  Global cover"
    )

    # ── 6. Generate EPUB ──────────────────────────────────────────────────────
    console.print()
    now      = datetime.now()
    filename = f"{epub_label('digest_title')} - {format_digest_timestamp(now)}.epub"
    out_path = OUTPUT_DIR / filename

    with console.status("[cyan]Generating EPUB…[/cyan]"):
        generate_epub(processed_sections, section_covers, global_cover, out_path)

    # Record what was picked so the dashboard can review it and drop stories
    # without another AI pass. Never let bookkeeping sink a finished digest.
    issue_id = 0
    try:
        issue_id = issues.record_issue(
            out_path, processed_sections, _overflow_section_name()
        )
        console.print(f"   [dim]issue #{issue_id} recorded for review[/dim]")
        issues.prune_issues(settings.output_keep_issues)
    except Exception as e:  # pragma: no cover - defensive
        console.print(f"  [yellow]⚠  could not record issue: {e}[/yellow]")

    _prune_old_issues(settings.output_keep_issues)

    total_final = sum(len(v) for v in processed_sections.values())
    console.print(f"\n[bold green]✅  Done![/bold green]  {total_final} articles saved.")
    console.print(f"   [dim]{out_path}[/dim]\n")

    # ── 7. Send to Kindle ─────────────────────────────────────────────────────
    if no_kindle or not settings.kindle_delivery_enabled:
        reason = "--no-kindle" if no_kindle else "kindle_delivery_enabled=false"
        console.print(f"[dim]  Skipped Kindle delivery ({reason}).[/dim]")
    else:
        console.print("[cyan]📬  Sending to Kindle…[/cyan]")
        send_to_kindle(out_path, settings)

    # ── 8. Copy to iCloud Books (syncs to iPhone via iCloud) ──────────────────
    if no_books or not settings.books_delivery_enabled:
        reason = "--no-books" if no_books else "books_delivery_enabled=false"
        console.print(f"[dim]  Skipped iCloud Books copy ({reason}).[/dim]")
    else:
        console.print("[cyan]📚  Copying to iCloud Books…[/cyan]")
        copy_to_icloud_books(out_path, settings)

    return out_path, issue_id


def _brave_context_backfill(articles: list[dict], settings) -> int:
    """Second pass: ask Brave for the text of articles we could not extract.

    Brave's LLM Context endpoint returns page content it has already
    extracted, so it reaches articles whose own page refused us. It is a
    fallback and not a replacement, because measured against our own
    extraction it wins only where ours fails:

        This Is Anfield   117 chars ours ->  2161 Brave
        artnet            182 chars ours ->  2202 Brave
        NPR             18031 chars ours ->  3464 Brave

    Hence the rule: a result is used only when it beats what we already have
    by `brave_context_min_gain`. That makes it a strict improvement on every
    host, so no allowlist is needed to keep it from making an article worse,
    and the margin stops a +12-character "win" from discarding a real
    extraction.

    Returns how many bodies it improved. Costs one request per stub, so it
    does nothing unless `brave_context_enabled` is on and a key is present.
    """
    if not getattr(settings, "brave_context_enabled", False):
        return 0
    key = brave_news.api_key(settings)
    if not key:
        console.print("  [yellow]⚠  Brave context is on but no API key is set[/yellow]")
        return 0

    floor = max(1, int(getattr(settings, "brave_context_min_chars", 900)))
    gain = max(1, int(getattr(settings, "brave_context_min_gain", 300)))
    stubs = [
        art for art in articles
        if len((art.get("content") or "").strip()) < floor
        and (art.get("url") or "").strip()
        and (art.get("title") or "").strip()
    ]
    if not stubs:
        return 0

    improved = 0
    with console.status(
        f"  Asking Brave for {len(stubs)} article(s) we could not extract…"
    ):
        for art in stubs:
            text = brave_news.context_text(
                art["title"],
                art["url"],
                max_tokens=int(getattr(settings, "brave_context_tokens", 8192)),
                country=getattr(settings, "brave_country", "us"),
                search_lang=getattr(settings, "brave_search_lang", "en"),
                key=key,
            )
            have = len((art.get("content") or "").strip())
            # A handful of characters more is not worth discarding a real
            # extraction for, so require a real gain, not just any gain.
            if len(text) >= have + gain:
                if not art.get("rss_snippet"):
                    art["rss_snippet"] = art.get("content", "")
                art["content"] = text
                art["via_context"] = "brave"
                improved += 1

    console.print(
        f"  [green]✓[/green]  Brave filled in [bold]{improved}[/bold]"
        f" / {len(stubs)} unreadable article(s)"
    )
    return improved


def fetch_bodies(articles: list[dict]) -> int:
    """Phase two: download each article's text in place. Returns how many hit.

    An article whose fetch fails keeps whatever the feed gave us, so it can
    still be summarised from its snippet or dropped later as headline-only.
    """
    if not articles:
        return 0

    reset_stats()
    total = len(articles)
    fetched = 0

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
        transient=True,
    ) as prog:
        task = prog.add_task(
            f"Fetching full content for {total} articles…", total=total
        )
        with ThreadPoolExecutor(max_workers=10) as workers:
            future_to_art = {
                workers.submit(fetch_article_content, art["url"]): art
                for art in articles
            }
            for fut in as_completed(future_to_art):
                art = future_to_art[fut]
                content = fut.result()
                if content:
                    if not art.get("rss_snippet"):
                        art["rss_snippet"] = art.get("content", "")
                    art["content"] = content
                    fetched += 1
                prog.advance(task)

    console.print(
        f"[green]✓[/green]  Full content retrieved for "
        f"[bold]{fetched}[/bold] / {total} articles"
        + (f" [dim]({total - fetched} unavailable/paywalled)[/dim]"
           if fetched < total else "")
    )
    log_summary(console)

    # Articles our own fetch could not read get one more chance, from content
    # Brave already extracted. Only ever replaces a body with a longer one.
    try:
        fetched += _brave_context_backfill(articles, get_settings())
    except Exception as exc:
        console.print(f"  [yellow]⚠  Brave context skipped: {exc}[/yellow]")

    for art in articles:
        full = len(art.get("content") or "") >= article_store.FULL_MIN_CHARS
        # Brave returns chosen passages, however long, and not the article.
        art["body_status"] = (
            article_store.FULL if full and not art.get("via_context")
            else article_store.PREVIEW
        )
    return fetched


def load_saved_bodies(articles: list[dict], settings) -> None:
    """Fill in each saved story's text and `body_status`, in place.

    Uses the reader's store, so a story already opened is not downloaded
    again, and one downloaded here opens instantly afterwards.
    """
    # Fewer than the store's own workers, so the reader is never starved.
    with ThreadPoolExecutor(max_workers=6) as workers:
        opened = list(workers.map(
            lambda art: article_store.open_article(art["pool_article_id"], retry=True),
            articles,
        ))
    reasons: Counter = Counter()
    for art, got in zip(articles, opened):
        if got and got["reason"]:
            reasons[got["reason"]] += 1
        art["body_status"] = got["status"] if got else article_store.PREVIEW
        if got and got["content"]:
            art["content"] = got["content"]

    missing = [a for a in articles if a["body_status"] != article_store.FULL]
    console.print(
        f"[green]✓[/green]  Full text for [bold]{len(articles) - len(missing)}[/bold]"
        f" / {len(articles)} stories"
        + "".join(f" [dim]· {r}: {n}[/dim]" for r, n in reasons.most_common())
    )
    try:
        _brave_context_backfill(missing, settings)
    except Exception as exc:  # noqa: BLE001 - a paid extra must not stop a book
        console.print(f"  [yellow]⚠  Brave context skipped: {exc}[/yellow]")
    for art in missing:
        art["body_status"] = (
            article_store.PREVIEW if art["content"] else article_store.FAILED
        )


def _without_previews(articles: list[dict], settings) -> list[dict]:
    """Drop preview-only stories when `book_include_previews` is off."""
    if settings.book_include_previews:
        return articles
    return [a for a in articles if a.get("body_status") != article_store.PREVIEW]


def _brave_articles(settings) -> dict[str, list[dict]]:
    """Brave Search results per section, or {} when it is off or unkeyed.

    Separate from the RSS fetch so a missing key, an exhausted quota or a 500
    costs nothing but the feeds it would have added.
    """
    if not settings.brave_enabled:
        return {}
    queries = brave_news.parse_queries(settings.brave_queries)
    if not queries:
        console.print("  [yellow]⚠  Brave is on but brave_queries is empty[/yellow]")
        return {}
    if not brave_news.api_key(settings):
        console.print("  [yellow]⚠  Brave is on but no API key is set[/yellow]")
        return {}

    console.print(
        f"  [dim]Brave: {len(queries)} quer{'y' if len(queries) == 1 else 'ies'}, "
        f"freshness={settings.brave_freshness}[/dim]"
    )
    found = brave_news.fetch_sections(
        queries,
        count=settings.brave_count,
        freshness=settings.brave_freshness,
        country=settings.brave_country,
        search_lang=settings.brave_search_lang,
    )
    total = sum(len(v) for v in found.values())
    console.print(f"[green]✓[/green]  Brave returned [bold]{total}[/bold] articles")
    return found


def fetch_and_screen(selected: dict, settings) -> list[dict]:
    """Phase one: fetch every feed, drop duplicates, screen on titles.

    Returns the surviving candidates, ranked, each tagged with its category.
    Deliberately stops before the body fetch: everything up to here is cheap
    (two AI calls, no article downloads), which is what makes it safe to run
    unattended and to hand to a human for picking.
    """
    brave_only = settings.brave_enabled and settings.brave_mode == "primary"
    if not selected and not brave_only:
        return []
    if brave_only:
        selected = {}

    total_feeds = sum(len(v) for v in selected.values())
    raw_sections: dict[str, list] = {cat: [] for cat in selected}

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
        transient=True,
    ) as prog:
        task = prog.add_task(f"Fetching {total_feeds} feeds…", total=total_feeds)

        with ThreadPoolExecutor(max_workers=10) as workers:
            futures = {
                workers.submit(fetch_feed, name, url): cat
                for cat, srcs in selected.items()
                for name, url in srcs.items()
            }
            for fut in as_completed(futures):
                cat = futures[fut]
                for art in fut.result():
                    art["category"] = cat
                    raw_sections[cat].append(art)
                prog.advance(task)

    total_raw = sum(len(v) for v in raw_sections.values())
    if selected:
        console.print(f"[green]✓[/green]  Fetched [bold]{total_raw}[/bold] raw articles")

    for section, found in _brave_articles(settings).items():
        raw_sections.setdefault(section, []).extend(found)

    flat_raw = [art for arts in raw_sections.values() for art in arts]
    if not flat_raw:
        return []
    flat_raw, dupes = dedupe_articles(flat_raw)
    _log_dedupe(dupes)

    # Age first, then history: both are free, and screening fewer titles is
    # cheaper than screening them and discarding the result.
    flat_raw, stale = filter_by_age(flat_raw, settings.max_article_age_days)
    if stale:
        console.print(
            f"  [dim]✗  dropped {len(stale)} older than "
            f"{settings.max_article_age_days}d[/dim]"
        )

    if settings.seen_memory_days > 0:
        flat_raw, already = seen.filter_seen(flat_raw, settings.seen_memory_days)
        if already:
            console.print(
                f"  [dim]✗  dropped {len(already)} already offered "
                f"in an earlier pool[/dim]"
            )

    screened, screened_out = prefilter_by_title(flat_raw, settings.prefilter_keep)
    if screened_out:
        console.print(
            f"  [dim]✗  screened out {len(screened_out)} by title "
            f"(kept {len(screened)})[/dim]"
        )
    return screened


def run_pool(selected: dict, settings) -> int | None:
    """Build a candidate pool and stop. Cheap enough to run unattended."""
    candidates = fetch_and_screen(selected, settings)
    if not candidates:
        console.print("[yellow]No candidates — nothing to pool.[/yellow]")
        return None

    pool_id = pool_store.record_pool(candidates)
    pool_store.prune_pools(settings.output_keep_issues)
    article_store.prune_texts(settings.article_keep_days)
    # Remember what was offered, not what was fetched: a headline the screen
    # dropped was never shown to anyone and may come back tomorrow.
    if settings.seen_memory_days > 0:
        seen.record_seen(candidates)
        seen.prune_seen(settings.seen_memory_days)
    by_section: Counter = Counter(a.get("category", "") for a in candidates)
    console.print(
        f"\n[bold green]✅  Pool #{pool_id}[/bold green]  "
        f"{len(candidates)} candidates across {len(by_section)} sections."
    )
    for section, count in by_section.most_common():
        console.print(f"   [dim]{section}: {count}[/dim]")
    console.print(
        "\n   [dim]Read and save them in the dashboard's feed.[/dim]\n"
    )
    return pool_id


def run_build(
    pool_id: int | None,
    settings,
    *,
    no_kindle: bool = False,
    no_books: bool = False,
    include_published: bool = False,
) -> dict | None:
    """Summarise saved stories and publish them as a book.

    Takes every saved story from every pool, or one pool's when `pool_id` is
    given. Stories already in a book are left out unless `include_published`.

    The human has already curated, so the score threshold and the per-issue cap
    are not applied — the picks are the issue. Sections are still ordered by
    score, and the result is recorded like any other issue.

    Returns path, issue_id, the number of stories and previews, and the titles
    that could not be included; or None when there is nothing to publish.
    """
    if pool_id is None:
        picked = story_store.saved_articles(include_published=include_published)
    else:
        picked = pool_store.picked_articles(
            pool_id, include_published=include_published
        )
    if not picked:
        console.print(
            "[yellow]No saved stories are waiting for a book.[/yellow]\n"
            "   [dim]Save some in the dashboard's feed, then build again. "
            "--include-published repeats earlier ones.[/dim]"
        )
        return None

    console.print(
        f"[cyan]Building from [bold]{len(picked)}[/bold] saved stories[/cyan]"
    )
    load_saved_bodies(picked, settings)
    # With no text at all there is only a headline, and a summary written from
    # a headline would be invented.
    usable = [a for a in picked if a["body_status"] != article_store.FAILED]
    usable = _without_previews(usable, settings)

    kept: list[dict] = []
    if usable:
        console.print()
        console.print("[cyan]🤖  Running AI processing…[/cyan]")
        with console.status("  Summarising your picks…"):
            processed = process_articles(usable)
        kept, dropped = filter_headline_only(processed)
        _log_headline_drops(dropped)

    kept_ids = [a["pool_article_id"] for a in kept]
    left_out = [a["title"] for a in picked if a["pool_article_id"] not in kept_ids]
    if left_out:
        console.print(f"  [yellow]⚠  left out {len(left_out)}, still saved:[/yellow]")
        for title in left_out:
            console.print(f"     · {title}", style="dim", markup=False)
    if not kept:
        console.print("[yellow]No readable articles among your picks.[/yellow]")
        return None

    sections: dict[str, list] = {}
    for art in kept:
        sections.setdefault(art.get("category", "") or "Digest", []).append(art)
    for arts in sections.values():
        arts.sort(key=article_rank_sort_key)

    console.print(
        f"  [green]✓[/green]  [bold]{len(kept)}[/bold] articles kept "
        f"across {len(sections)} sections"
    )

    result = assemble_and_deliver(
        sections, [], [], settings, no_kindle=no_kindle, no_books=no_books
    )
    if not result:
        return None
    out_path, issue_id = result
    pool_store.mark_published(kept_ids, issue_id)
    if issue_id:
        for pid in {a["pool_id"] for a in kept}:
            pool_store.mark_built(pid, issue_id)
    return {
        "path": out_path,
        "issue_id": issue_id,
        "stories": len(kept),
        "previews": sum(a["body_status"] == article_store.PREVIEW for a in kept),
        "left_out": left_out,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="BiteSIze news digest for Kindle")
    parser.add_argument(
        "--all",
        action="store_true",
        help="Include all categories and sources without prompting",
    )
    parser.add_argument(
        "--pool",
        action="store_true",
        help="Fetch and screen only; store a candidate pool to pick from",
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Summarise the saved stories and publish them",
    )
    parser.add_argument(
        "--pool-id",
        type=int,
        default=None,
        help="Build one pool only (default: saved stories from every pool)",
    )
    parser.add_argument(
        "--include-published",
        action="store_true",
        help="With --build, repeat stories that are already in a book",
    )
    parser.add_argument(
        "--no-kindle",
        action="store_true",
        help="Write EPUB only; skip SMTP delivery to Kindle",
    )
    parser.add_argument(
        "--no-books",
        action="store_true",
        help="Skip copying the EPUB to the iCloud Books library",
    )
    args = parser.parse_args()

    load_env()
    settings = get_settings()
    sources_tree = settings_store.load_sources_tree(enabled_only=True)
    full_config = sources_config_from_settings(settings, sources_tree or {})
    integrations = dict(full_config.get("integrations", {}))
    if not (args.all or settings.cli_select_all_sources):
        integrations = select_integrations(full_config)

    if not sources_tree and not any(integrations.values()):
        console.print(
            "[red]Error:[/red] No RSS sources configured. "
            "Run [bold]python dashboard.py[/bold] to add feeds."
        )
        sys.exit(1)

    selected = build_selected_sources(settings, args, sources_tree or {})

    if not selected and not any(integrations.values()):
        console.print("[yellow]No sources selected — exiting.[/yellow]")
        return

    if args.pool:
        run_pool(selected, settings)
        return

    if args.build:
        run_build(
            args.pool_id, settings,
            no_kindle=args.no_kindle, no_books=args.no_books,
            include_published=args.include_published,
        )
        return

    inbox_articles: list[dict] = []
    if integrations.get("gmail"):
        console.print("[cyan]Fetching Gmail…[/cyan]")
        with console.status("  Fetching threads…"):
            threads = get_gmail_threads(
                settings.gmail_max_threads,
                settings.gmail_lookback_hours,
            )
        if threads:
            console.print(f"  [green]✓[/green]  {len(threads)} threads fetched")
            with console.status("  Triaging inbox…"):
                inbox_articles = process_email_threads(threads)
            if inbox_articles:
                console.print(
                    f"  [green]✓[/green]  {len(inbox_articles)} threads kept"
                )
        else:
            console.print(
                "  [yellow]⚠  No Gmail threads — skipping Inbox section[/yellow]"
            )

    calendar_articles: list[dict] = []
    if integrations.get("google_calendar"):
        console.print("[cyan]Fetching Google Calendar…[/cyan]")
        with console.status("  Fetching events…"):
            events = get_calendar_events(
                settings.calendar_lookahead_days,
                settings.calendar_lookback_days,
            )
        total_events = len(events.get("today", [])) + len(events.get("upcoming", []))
        if total_events:
            console.print(f"  [green]✓[/green]  {total_events} events fetched")
            with console.status("  Formatting calendar…"):
                calendar_articles = format_calendar_section(events)
        else:
            console.print(
                "  [yellow]⚠  No calendar events — skipping Calendar section[/yellow]"
            )

    screened = fetch_and_screen(selected, settings)
    raw_sections = {cat: [] for cat in selected}
    for art in screened:
        cat = art.get("category", "")
        if cat in raw_sections:
            raw_sections[cat].append(art)
    total_raw = sum(len(v) for v in raw_sections.values())
    fetched = 0

    # ── 2. Fetch full article content in parallel ─────────────────────────────
    if selected:
        fetched = fetch_bodies(
            [art for arts in raw_sections.values() for art in arts]
        )

    # ── 3. AI processing (Gemini) ─────────────────────────────────────────────
    kept_flat: list[dict] = []
    overflow_flat: list[dict] = []
    processed_sections: dict[str, list] = {}

    if selected:
        console.print()
        console.print("[cyan]🤖  Running AI processing…[/cyan]")

        flat_articles = _without_previews(
            [art for arts in raw_sections.values() for art in arts], settings
        )

        with console.status("  Filtering and summarising articles…"):
            processed_flat = process_articles(flat_articles)

        # ── 3.5 Drop headline-only articles (no readable body or summary) ─────────
        kept_flat, dropped_flat = filter_headline_only(processed_flat)
        _log_headline_drops(dropped_flat)
        kept_flat, overflow_flat = _apply_interest_filter(kept_flat)

        processed_sections = {cat: [] for cat in selected}
        for art in kept_flat:
            cat = art.get("category", "")
            if cat in processed_sections:
                processed_sections[cat].append(art)

        # Highest relevance first within each section (Kindle spine + indexes follow this order).
        for cat in processed_sections:
            processed_sections[cat].sort(key=article_rank_sort_key)

        total_filtered = total_raw - len(kept_flat)
        console.print(
            f"  [green]✓[/green]  [bold]{len(kept_flat)}[/bold] articles kept"
            + (f", [dim]{total_filtered} filtered[/dim]" if total_filtered else "")
        )

    if inbox_articles:
        processed_sections["Inbox"] = inbox_articles
    if calendar_articles:
        processed_sections["Calendar"] = calendar_articles

    # Stories that cleared the score threshold but lost their slot to
    # balancing. They are already summarised, so carrying them costs nothing
    # but EPUB bytes, and they go last so the balanced issue reads first.
    overflow_cap = settings.overflow_section_max
    if overflow_flat and overflow_cap > 0:
        name = _overflow_section_name()
        _CUSTOM_COVER_SECTIONS.add(name)
        processed_sections[name] = overflow_flat[:overflow_cap]
        console.print(
            f"  [dim]+  {len(processed_sections[name])} in “{name}”[/dim]"
        )

    if not kept_flat and not inbox_articles and not calendar_articles:
        console.print("[yellow]No readable articles left — exiting.[/yellow]")
        return

    assemble_and_deliver(
        processed_sections,
        inbox_articles,
        calendar_articles,
        settings,
        no_kindle=args.no_kindle,
        no_books=args.no_books,
    )


if __name__ == "__main__":
    main()
