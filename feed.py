import calendar
import html
import re
import time
from datetime import datetime
from urllib.parse import urljoin

import certifi
import feedparser
import requests
import trafilatura
import urllib3
from bs4 import BeautifulSoup

import page_check
from config import console, get_settings


def _download_url(url: str, quiet: bool = False) -> bytes | None:
    """Fetch URL bytes using certifi-backed TLS (macOS Python venv safe)."""
    settings = get_settings()
    try:
        response = requests.get(
            url,
            timeout=settings.feed_timeout,
            headers={"User-Agent": settings.user_agent},
            verify=certifi.where(),
            allow_redirects=True,
        )
        response.raise_for_status()
        return response.content
    except requests.RequestException as exc:
        if not quiet:
            console.print(f"  [yellow]⚠  fetch failed {url}: {exc}[/yellow]")
        return None


def _download_within(
    url: str, seconds: float, report: dict | None = None
) -> bytes | None:
    """Like `_download_url`, but bounded by total time rather than per read.

    A `requests` timeout restarts with every chunk, so a server that trickles
    bytes can hold a plain GET open far past it. `report` is filled with the
    HTTP status and, when nothing is returned, the reason.
    """
    report = {} if report is None else report
    settings = get_settings()
    give_up = time.monotonic() + seconds
    try:
        with requests.get(
            url,
            timeout=min(settings.feed_timeout, seconds),
            headers={"User-Agent": settings.user_agent},
            verify=certifi.where(),
            allow_redirects=True,
            stream=True,
        ) as response:
            report["http_status"] = response.status_code
            if not response.ok:
                report["reason"] = page_check.reason_for_status(response.status_code)
                return None
            chunks = []
            # read1 returns whatever has arrived. iter_content would sit waiting
            # to fill its buffer, and the clock would never be looked at.
            while chunk := response.raw.read1(65536, decode_content=True):
                if time.monotonic() > give_up:
                    report["reason"] = page_check.TIMEOUT
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
    except (requests.RequestException, urllib3.exceptions.HTTPError, OSError) as exc:
        report["reason"] = page_check.reason_for_error(exc)
        return None


def clean_html(raw: str) -> str:
    """Strip HTML tags, remove boilerplate nodes, collapse whitespace."""
    if not raw:
        return ""
    soup = BeautifulSoup(raw, "lxml")
    for tag in soup.find_all(["script", "style", "nav", "footer", "aside",
                               "figure", "figcaption", "noscript", "iframe"]):
        tag.decompose()
    text = soup.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def truncate(text: str, max_chars: int | None = None) -> str:
    """Trim to max_chars, breaking on a word boundary."""
    if max_chars is None:
        max_chars = get_settings().truncate_chars
    if len(text) <= max_chars:
        return text
    return text[:max_chars].rsplit(" ", 1)[0] + "…"


def _normalize_body(body: str, title: str) -> str:
    """Return body text, treating title-echo snippets as empty."""
    body = (body or "").strip()
    title = (title or "").strip()
    if not body:
        return ""
    if title and body.lower() == title.lower():
        return ""
    if len(body) < 80 and title and body.lower() in title.lower():
        return ""
    return body


def has_readable_content(
    article: dict,
    min_body: int | None = None,
    min_summary: int | None = None,
) -> bool:
    """True when an article has enough body text or an AI/RSS summary to read."""
    s = get_settings()
    if min_body is None:
        min_body = s.min_body_chars
    if min_summary is None:
        min_summary = s.min_summary_chars
    body = _normalize_body(article.get("content", ""), article.get("title", ""))
    summary = (article.get("summary") or "").strip()
    return len(body) >= min_body or len(summary) >= min_summary


def _dedupe_key(title: str) -> str:
    """Normalised title for duplicate detection: case, spacing, punctuation."""
    t = re.sub(r"\s+", " ", (title or "").strip().lower())
    return re.sub(r"[^\w\s]", "", t).strip()


# Titles shorter than this are not matched by containment — too many false
# positives ("Liverpool latest" is inside plenty of unrelated headlines).
_CONTAINMENT_MIN_CHARS = 24


def dedupe_articles(articles: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split articles into unique vs duplicate-of-an-earlier-one.

    Overlapping feeds carry the same story — a club feed and its parent sport
    feed, a wire service and the paper that runs it. Deduping here, before the
    body fetch, saves both the fetch and the AI call as well as keeping repeats
    out of the book. The first occurrence wins, so feed order decides which
    source is credited.
    """
    kept: list[dict] = []
    dropped: list[dict] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()

    for art in articles:
        url = (art.get("url") or "").strip()
        key = _dedupe_key(art.get("title", ""))

        if url and url in seen_urls:
            dropped.append(art)
            continue
        if key and key in seen_titles:
            dropped.append(art)
            continue
        if key and len(key) > _CONTAINMENT_MIN_CHARS and any(
            key in prev or prev in key for prev in seen_titles
            if len(prev) > _CONTAINMENT_MIN_CHARS
        ):
            dropped.append(art)
            continue

        if url:
            seen_urls.add(url)
        if key:
            seen_titles.add(key)
        kept.append(art)

    return kept, dropped


def filter_by_age(
    articles: list[dict],
    max_age_days: int,
    *,
    now: float | None = None,
) -> tuple[list[dict], list[dict]]:
    """Split articles into recent-enough vs too old. 0 days disables the check.

    Feeds serve far more than the last day. Modern Farmer's feed carries
    evergreen and seasonal posts — "April Seed Starting" was still being
    offered in November — and the Substacks under Opinion hold roughly twenty
    back issues, so without an age bound every one of them is a candidate
    every morning. Dropping them here, before the title screen, also saves the
    tokens spent screening them.

    An article whose feed gave no date (`published_ts` 0) is kept. Several
    feeds publish no dates at all, and treating unknown as ancient would
    silently delete those sources entirely.
    """
    if max_age_days <= 0:
        return list(articles), []

    # Whole seconds on both sides: published_ts is an int, so comparing it
    # against a float cutoff makes an article exactly on the boundary fall
    # one side or the other depending on the sub-second remainder.
    cutoff = int(time.time() if now is None else now) - max_age_days * 86400
    kept: list[dict] = []
    dropped: list[dict] = []
    for art in articles:
        ts = art.get("published_ts") or 0
        (kept if not ts or ts >= cutoff else dropped).append(art)
    return kept, dropped


def filter_headline_only(
    articles: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Split articles into kept vs headline-only (unreadable on Kindle)."""
    kept: list[dict] = []
    dropped: list[dict] = []
    for art in articles:
        if has_readable_content(art):
            kept.append(art)
        else:
            dropped.append(art)
    return kept, dropped


def fetch_article_content(url: str) -> str:
    """
    Fetch the full text of an article using trafilatura.
    Falls back to archive mirrors when direct fetch fails or hits a paywall.
    Returns extracted plain text, or empty string on failure.
    """
    from paywall import fetch_with_paywall_bypass

    text, _source = fetch_with_paywall_bypass(url)
    return text


def _entry_timestamp(entry) -> int:
    """Seconds since the epoch, or 0 when the feed gives no date.

    feedparser hands back a UTC tuple. Reading it as local time, as this once
    did, shifts every story's age by the machine's UTC offset.
    """
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    try:
        return max(0, calendar.timegm(parsed)) if parsed else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _pixels(value) -> int:
    match = re.match(r"\s*(\d+)", str(value or ""))
    return int(match.group(1)) if match else 0


def _entry_image(entry, raw_html: str, link: str) -> str:
    """The best picture an entry offers, or "".

    Publishers' own media tags first, then an image enclosure, then the first
    real `<img>` in the body. Nothing is downloaded to find one.
    """
    def is_image(item) -> bool:
        kind = item.get("type") or ""
        return item.get("medium") == "image" or kind.startswith("image/") or (
            not kind and not item.get("medium")
        )

    media = [m for m in entry.get("media_content") or [] if is_image(m)]
    media.sort(key=lambda m: _pixels(m.get("width")), reverse=True)
    found = [m.get("url") for m in media]
    found += [t.get("url") for t in entry.get("media_thumbnail") or []]
    found += [
        e.get("href") for e in entry.get("enclosures") or []
        if (e.get("type") or "").startswith("image/")
    ]
    if raw_html and "<img" in raw_html.lower():
        for img in BeautifulSoup(raw_html, "lxml").find_all("img"):
            # Feeds carry one-pixel images that only count opens.
            if 0 < _pixels(img.get("width")) < 50 or 0 < _pixels(img.get("height")) < 50:
                continue
            found.append(img.get("src"))

    for url in found:
        url = urljoin(link or "", (url or "").strip()) if url else ""
        if url.lower().startswith(("http://", "https://")):
            return url
    return ""


def fetch_feed(
    source_name: str,
    url: str,
    max_articles: int | None = None,
) -> list[dict]:
    """Fetch one RSS feed; return a list of cleaned article dicts."""
    if max_articles is None:
        max_articles = get_settings().max_articles_per_feed
    try:
        raw = _download_url(url)
        if raw is None:
            return []
        feed = feedparser.parse(raw)
        if feed.bozo and not feed.entries:
            exc = getattr(feed, "bozo_exception", None)
            if exc:
                console.print(f"  [yellow]⚠  {source_name}: {exc}[/yellow]")
            return []
        articles = []
        for entry in feed.entries[:max_articles]:
            content = ""
            if getattr(entry, "content", None):
                content = entry.content[0].get("value", "")
            if not content:
                content = getattr(entry, "summary", "") or getattr(entry, "description", "")

            title   = html.unescape((entry.get("title") or "").strip())
            link    = entry.get("link", "")
            content_clean = clean_html(content)

            published_ts = _entry_timestamp(entry)
            published = (
                datetime.fromtimestamp(published_ts).strftime("%H:%M")
                if published_ts else ""
            )

            if title:
                articles.append({
                    "source":    source_name,
                    "category":  "",   # set by caller after fetch
                    "title":     title,
                    "content":   content_clean,
                    "rss_snippet": content_clean,
                    "url":       link,
                    "published": published,
                    "published_ts": published_ts,
                    "image_url": _entry_image(entry, content, link),
                    "via":       "rss",
                    "summary":   "",
                })
        return articles

    except Exception as exc:
        console.print(f"  [yellow]⚠  {source_name}: {exc}[/yellow]")
        return []
