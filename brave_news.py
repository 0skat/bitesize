"""Brave Search as an article source, alongside or instead of RSS.

RSS is what a publisher chooses to syndicate. Some of the sources worth
reading do not offer a usable feed at all — Reuters retired its public ones,
which is why this fork fell back to Guardian World and Deutsche Welle — and the
feeds that do exist carry whatever the publisher leaves in them, including
evergreen posts from April.

Brave's news endpoint inverts both problems: results are query-driven, so a
section can ask for exactly what it wants, and `freshness=pd` bounds them to
the last 24 hours at the source instead of filtering afterwards. `site:` in a
query pins a publisher that has no feed.

Articles come back in the same shape `feed.fetch_feed` returns, so everything
downstream — dedupe, the age filter, the title screen, the pool — is unchanged.

Costs money per call, so nothing here runs unless `brave_enabled` is on and a
key is present. Search is $5 per 1,000 requests against $5 of monthly credit,
which at one query per section per day is about $1.50 a month.
"""

from __future__ import annotations

import html
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import requests

from config import console, get_settings

ENDPOINT = "https://api.search.brave.com/res/v1/news/search"

# A different product from news search: it returns page content Brave has
# already extracted, rather than a one-line description. Measured against our
# own fetch, it is the right tool only where ours fails — on an article we
# already extract well it returns less (NPR 3.5k against our 18k), and on one
# we cannot read at all it returns thousands of characters where we had a
# single line (This Is Anfield 117 -> 2161). Same key, same Search plan.
CONTEXT_ENDPOINT = "https://api.search.brave.com/res/v1/llm/context"

# Brave's own ceilings for the context endpoint.
MAX_CONTEXT_TOKENS = 32768
MAX_CONTEXT_SNIPPETS = 256

# Brave's own cap. Asking for more is rejected rather than clamped.
MAX_COUNT = 50

FRESHNESS = {"pd": "past 24 hours", "pw": "past week", "pm": "past month", "py": "past year"}


def api_key(settings: Any = None) -> str:
    """The key, from the settings database or the environment.

    Checked in that order so the dashboard can hold it, while a shell or a
    systemd unit can override without touching the database.
    """
    settings = settings or get_settings()
    return (
        os.environ.get("BRAVE_API_KEY")
        or getattr(settings, "brave_api_key", "")
        or ""
    ).strip()


def _publisher(result: dict[str, Any]) -> str:
    """A readable source name: Brave's own label, else the hostname."""
    meta = result.get("meta_url") or {}
    for candidate in (
        (result.get("profile") or {}).get("name"),
        meta.get("netloc"),
        meta.get("hostname"),
    ):
        if candidate:
            return str(candidate).removeprefix("www.")
    host = urlsplit(result.get("url") or "").netloc
    return host.removeprefix("www.") or "Brave Search"


_AGE_UNITS = {
    "second": 1, "seconds": 1, "minute": 60, "minutes": 60,
    "hour": 3600, "hours": 3600, "day": 86400, "days": 86400,
    "week": 604800, "weeks": 604800, "month": 2592000, "months": 2592000,
    "year": 31536000, "years": 31536000,
}


def _timestamp(result: dict[str, Any], *, now: float | None = None) -> int:
    """Seconds since the epoch for a result, or 0 when it cannot be read.

    Brave gives `page_age` as an ISO timestamp on most results and `age` as
    prose ("3 hours ago") on some. 0 means unknown, which the age filter
    treats as keep — the same contract as an RSS entry with no date.
    """
    raw = (result.get("page_age") or "").strip()
    if raw:
        try:
            text = raw.replace("Z", "+00:00")
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            try:
                return int(parsedate_to_datetime(raw).timestamp())
            except (TypeError, ValueError):
                pass

    prose = (result.get("age") or "").strip().lower()
    if prose.endswith(" ago"):
        parts = prose[:-4].split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1] in _AGE_UNITS:
            delta = int(parts[0]) * _AGE_UNITS[parts[1]]
            return int((time.time() if now is None else now) - delta)
    return 0


def _plain(text: Any) -> str:
    """Brave text without its markup: matched words arrive inside `<strong>`.

    Tags go before entities are decoded, so an article that really is about
    `&lt;div&gt;` keeps the word.
    """
    text = re.sub(r"</?[a-zA-Z][^<>]*>", "", str(text or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _image(result: dict[str, Any]) -> str:
    """The result's thumbnail, preferring Brave's resized copy to the original."""
    thumb = result.get("thumbnail")
    if not isinstance(thumb, dict):
        return ""
    for url in (thumb.get("src"), thumb.get("original")):
        if isinstance(url, str) and url.lower().startswith(("http://", "https://")):
            return url
    return ""


def _to_article(result: dict[str, Any]) -> dict[str, Any] | None:
    """One Brave result in the shape the rest of the pipeline expects."""
    title = _plain(result.get("title"))
    url = (result.get("url") or "").strip()
    if not title or not url:
        return None

    extra = result.get("extra_snippets")
    texts = [result.get("description"), *(extra if isinstance(extra, list) else [])]
    # dict.fromkeys: Brave sometimes repeats the description as a snippet.
    texts = list(dict.fromkeys(t for t in map(_plain, texts) if t))
    snippet = " ".join(texts)

    ts = _timestamp(result)
    return {
        "source": _publisher(result),
        "category": "",          # set by the caller, as with fetch_feed
        "title": title,
        "content": snippet,
        "rss_snippet": snippet,
        # The same text in parts: one readable description to show in a list,
        # and the unrelated fragments Brave adds, which do not read on from it.
        "preview": texts[0] if texts else "",
        "extra_snippets": texts[1:],
        "image_url": _image(result),
        "url": url,
        "published": datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "",
        "published_ts": ts,
        "summary": "",
        "via": "brave",          # so a pool row can say where it came from
    }


def search_news(
    query: str,
    *,
    count: int = 20,
    freshness: str = "pd",
    country: str = "us",
    search_lang: str = "en",
    key: str | None = None,
    timeout: int | None = None,
) -> list[dict[str, Any]]:
    """One news search. Returns article dicts, or [] on any failure.

    Never raises: a paid API being down, rate-limited or misconfigured must
    degrade the morning run to its RSS sources, not abort it.
    """
    query = (query or "").strip()
    if not query:
        return []
    token = key if key is not None else api_key()
    if not token:
        console.print("  [yellow]⚠  Brave: no API key (BRAVE_API_KEY)[/yellow]")
        return []

    settings = get_settings()
    params = {
        "q": query,
        "count": max(1, min(int(count), MAX_COUNT)),
        "country": country,
        "search_lang": search_lang,
    }
    if freshness:
        params["freshness"] = freshness

    try:
        response = requests.get(
            ENDPOINT,
            params=params,
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": token,
            },
            timeout=timeout or getattr(settings, "feed_timeout", 15),
        )
    except requests.RequestException as exc:
        console.print(f"  [yellow]⚠  Brave: {exc}[/yellow]")
        return []

    if response.status_code == 429:
        console.print("  [yellow]⚠  Brave: rate limited (429)[/yellow]")
        return []
    if response.status_code == 401:
        console.print("  [yellow]⚠  Brave: key rejected (401)[/yellow]")
        return []
    if not response.ok:
        console.print(
            f"  [yellow]⚠  Brave: HTTP {response.status_code} for {query!r}[/yellow]"
        )
        return []

    try:
        payload = response.json()
    except ValueError:
        console.print("  [yellow]⚠  Brave: response was not JSON[/yellow]")
        return []

    results = payload.get("results")
    if not isinstance(results, list):
        return []

    articles = []
    for result in results:
        if isinstance(result, dict):
            art = _to_article(result)
            if art:
                articles.append(art)
    return articles


def parse_queries(raw: str) -> dict[str, str]:
    """`Section = query` lines into a mapping. Blank lines and # are ignored.

    Plain text rather than JSON because this is edited by hand in a textarea,
    and a missing brace should not cost someone their morning run.
    """
    queries: dict[str, str] = {}
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        section, _, query = line.partition("=")
        section, query = section.strip(), query.strip()
        if section and query:
            queries[section] = query
    return queries


def fetch_sections(
    queries: dict[str, str],
    *,
    count: int = 20,
    freshness: str = "pd",
    country: str = "us",
    search_lang: str = "en",
    key: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Run one search per section. Returns {section: [articles]}.

    Sequential on purpose: this is a handful of calls against a paid, rate
    limited API, and the whole point is that it is cheap and predictable.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    for section, query in queries.items():
        articles = search_news(
            query,
            count=count,
            freshness=freshness,
            country=country,
            search_lang=search_lang,
            key=key,
        )
        for art in articles:
            art["category"] = section
        out[section] = articles
    return out


def _same_article(a: str, b: str) -> bool:
    """True when two URLs point at the same article.

    Host and path only, so http/https and a `www.` prefix do not cause a
    miss, but a different path never matches — returning some other
    publisher's text as this article's body would be worse than no body.
    """
    pa, pb = urlsplit((a or "").strip()), urlsplit((b or "").strip())
    host_a = pa.netloc.lower().removeprefix("www.").split(":")[0]
    host_b = pb.netloc.lower().removeprefix("www.").split(":")[0]
    if not host_a or host_a != host_b:
        return False
    return pa.path.rstrip("/") == pb.path.rstrip("/")


def _clean_context(snippets: list[Any]) -> str:
    """Brave's markdown chunks as plain paragraphs, one per line.

    The EPUB body renderer splits on newlines and escapes what it finds, so a
    literal `## Heading` would be printed as-is. Chunks are also relevance
    scored rather than contiguous, so this is a long excerpt of an article and
    not a verbatim copy of one.
    """
    lines: list[str] = []
    for snippet in snippets:
        for raw in str(snippet or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            # Markdown heading or bullet markers, left bare by the extractor.
            line = re.sub(r"^#{1,6}\s*", "", line)
            line = re.sub(r"^[-*+]\s+", "", line)
            line = re.sub(r"\s+", " ", line).strip()
            if line and line != "---":
                lines.append(line)
    return "\n".join(lines).strip()


def context_text(
    title: str,
    url: str,
    *,
    max_tokens: int = 8192,
    max_snippets: int = 50,
    country: str = "us",
    search_lang: str = "en",
    key: str | None = None,
    timeout: int | None = None,
) -> str:
    """Brave's extracted text for one article, or "" when it has none.

    Queried by headline, because the endpoint takes a query rather than a URL;
    only a result whose URL is the same article is used. Never raises, for the
    same reason `search_news` does not: this runs inside the morning build.
    """
    title = (title or "").strip()
    url = (url or "").strip()
    if not title or not url:
        return ""
    token = key if key is not None else api_key()
    if not token:
        return ""

    settings = get_settings()
    params = {
        "q": title,
        "maximum_number_of_tokens": max(1024, min(int(max_tokens), MAX_CONTEXT_TOKENS)),
        "maximum_number_of_snippets": max(1, min(int(max_snippets), MAX_CONTEXT_SNIPPETS)),
        "country": country,
        "search_lang": search_lang,
    }

    try:
        response = requests.get(
            CONTEXT_ENDPOINT,
            params=params,
            headers={"Accept": "application/json", "X-Subscription-Token": token},
            timeout=timeout or getattr(settings, "feed_timeout", 15),
        )
    except requests.RequestException as exc:
        console.print(f"  [yellow]⚠  Brave context: {exc}[/yellow]")
        return ""

    if not response.ok:
        console.print(
            f"  [yellow]⚠  Brave context: HTTP {response.status_code}[/yellow]"
        )
        return ""

    try:
        payload = response.json()
    except ValueError:
        console.print("  [yellow]⚠  Brave context: response was not JSON[/yellow]")
        return ""

    grounding = payload.get("grounding")
    if not isinstance(grounding, dict):
        return ""

    for bucket in grounding.values():
        if not isinstance(bucket, list):
            continue
        for item in bucket:
            if not isinstance(item, dict):
                continue
            if _same_article(item.get("url") or "", url):
                snippets = item.get("snippets")
                if isinstance(snippets, list):
                    return _clean_context(snippets)
    return ""
