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


def marked_paid(raw: bytes) -> bool:
    """Whether the page's own metadata says the article is not free to read.

    Publishers describe articles to search engines in JSON-LD, and paywalled
    ones carry `isAccessibleForFree: false`.
    """
    if b"isAccessibleForFree" not in raw:
        return False
    for script in BeautifulSoup(raw, "lxml").find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "", strict=False)
        except ValueError:
            continue
        for node in _nodes(data):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if str(node.get("isAccessibleForFree")).lower() == "false" and any(
                _ARTICLE_TYPE.search(str(t)) for t in types
            ):
                return True
    return False


def reason_for_page(raw: bytes, text: str) -> str:
    """Why a page that did arrive had too little text."""
    if _BOT_CHECK.search(raw):
        return REFUSED
    if marked_paid(raw) or _PAYWALL_TEXT.search(text):
        return PAYWALLED
    return NO_TEXT
