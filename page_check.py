"""Why a page gave no article.

A failed open used to end as a snippet with no explanation. These are the
reasons a reader can act on, told apart from the response alone. Nothing here
tries again in disguise: a refusal, a bot check or a paywall is reported and
left at that.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterator

import requests
import urllib3
from bs4 import BeautifulSoup

REFUSED = "refused"          # blocked, rate limited or shown a bot check
PAYWALLED = "paywalled"
MISSING = "missing"
SERVER = "server"            # the site's own error
TIMEOUT = "timeout"
UNREACHABLE = "unreachable"  # no answer at all: DNS, TLS, connection
NO_TEXT = "no_text"          # a page, but no article could be read from it

# Less than this is taken for a teaser, unless `is_whole`. `min_body_chars`
# (180) answers a different question, whether there is enough to print at all,
# and a paywall's opening paragraph passes it easily.
FULL_MIN_CHARS = 600

_BOT_CHECK = re.compile(
    rb"<title>\s*(just a moment|attention required|access denied|are you a robot"
    rb"|pardon our interruption)|cf-challenge|captcha-delivery\.com|px-captcha"
    rb"|_Incapsula_Resource",
    re.IGNORECASE,
)
_PAYWALL_TEXT = re.compile(
    r"subscribe to (?:continue|keep|read)|to continue reading|already a subscriber"
    r"|subscribers only|assine para|suscr[ií]bete para|contenido exclusivo para suscriptores",
    re.IGNORECASE,
)
_ARTICLE_TYPE = re.compile(r"(Article|BlogPosting|Report)$")


def reason_for_status(status: int) -> str:
    if status == 402:
        return PAYWALLED
    if status in (404, 410):
        return MISSING
    return SERVER if status >= 500 else REFUSED


def reason_for_error(exc: Exception) -> str:
    if isinstance(exc, (requests.Timeout, urllib3.exceptions.TimeoutError, TimeoutError)):
        return TIMEOUT
    return UNREACHABLE


def _nodes(data: Any) -> Iterator[dict]:
    if isinstance(data, dict):
        yield data
        yield from _nodes(data.get("@graph"))
    elif isinstance(data, list):
        for item in data:
            yield from _nodes(item)


def _published_data(raw: bytes) -> Iterator[dict]:
    """What the page tells search engines about itself, in JSON-LD."""
    if b"application/ld+json" not in raw:
        return
    for script in BeautifulSoup(raw, "lxml").find_all("script", type="application/ld+json"):
        try:
            yield from _nodes(json.loads(script.string or "", strict=False))
        except ValueError:
            continue


def _is(node: dict, pattern: re.Pattern) -> bool:
    types = node.get("@type")
    return any(pattern.search(str(t)) for t in (types if isinstance(types, list) else [types]))


def _free(node: dict) -> str:
    return str(node.get("isAccessibleForFree")).lower()


def marked_paid(raw: bytes) -> bool:
    """Whether the page's own metadata says the article is not free to read.

    Publishers describe articles to search engines in JSON-LD, and paywalled
    ones carry `isAccessibleForFree: false`.
    """
    return b"isAccessibleForFree" in raw and any(
        _free(node) == "false" and _is(node, _ARTICLE_TYPE) for node in _published_data(raw))


def _words(text: Any) -> str:
    return re.sub(r"\W+", "", str(text or ""))


def is_whole(raw: bytes, text: str) -> bool:
    """Whether a short text is all there is, rather than a teaser.

    Only on the publisher's word: the article is marked free, and the body it
    gives search engines is the text we already have.
    """
    if not text or b"articleBody" not in raw:
        return False
    have = _words(text)
    for node in _published_data(raw):
        body = str(node.get("articleBody") or "").strip()
        if (_is(node, _ARTICLE_TYPE) and _free(node) == "true"
                and body and not body.endswith(("...", "\u2026"))
                and _words(body) in have):
            return True
    return False


def live_updates(raw: bytes) -> str:
    """The entries of a live blog, as given to search engines, or "".

    Some live pages build their entries in a way the extractor drops, and
    leave only the introduction.
    """
    if b"liveBlogUpdate" not in raw or marked_paid(raw):
        return ""
    entries = []
    for node in _published_data(raw):
        updates = node.get("liveBlogUpdate")
        for update in updates if isinstance(updates, list) else [updates]:
            if isinstance(update, dict) and update.get("articleBody"):
                body = str(update["articleBody"])
                if "<" in body:
                    body = BeautifulSoup(body, "lxml").get_text(" ")
                headline = str(update.get("headline") or "").strip()
                entries.append(f"{headline}\n{body.strip()}".strip())
    return "\n".join(entries)


def reason_for_page(raw: bytes, text: str) -> str:
    """Why a page that did arrive had too little text."""
    if _BOT_CHECK.search(raw):
        return REFUSED
    if marked_paid(raw) or _PAYWALL_TEXT.search(text):
        return PAYWALLED
    return NO_TEXT
