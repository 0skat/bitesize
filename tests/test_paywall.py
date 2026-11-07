from unittest.mock import MagicMock, patch

import pytest

import paywall


class _Stub:
    """Only the two settings the fetch path reads."""

    def __init__(self, mirrors):
        self.paywall_mirrors_enabled = mirrors
        self.min_body_chars = 180


@pytest.fixture
def mirrors_on(monkeypatch):
    monkeypatch.setattr(paywall, "get_settings", lambda: _Stub(True))


@pytest.fixture
def mirrors_off(monkeypatch):
    monkeypatch.setattr(paywall, "get_settings", lambda: _Stub(False))


def test_fetch_with_paywall_bypass_direct_success(monkeypatch, mirrors_on):
    paywall.reset_stats()

    def fake_download(url, quiet=False):
        if "archive" not in url:
            return b"<html><body>" + b"x" * 300 + b"</body></html>"
        return None

    monkeypatch.setattr("feed._download_url", fake_download)
    monkeypatch.setattr(paywall, "_extract_text", lambda _: "x" * 300)

    text, source = paywall.fetch_with_paywall_bypass("https://example.com/a")
    assert len(text) >= 180
    assert source == "direct"
    stats = paywall.snapshot_stats()
    assert stats["direct_success"] == 1
    assert stats["mirror_success"] == 0


def test_fetch_with_paywall_bypass_uses_mirror(monkeypatch, mirrors_on):
    paywall.reset_stats()

    def fake_download(url, quiet=False):
        if "archive.is" in url:
            return b"<html><body>" + b"y" * 300 + b"</body></html>"
        return b"<html><body>short</body></html>"

    monkeypatch.setattr("feed._download_url", fake_download)
    monkeypatch.setattr(
        paywall,
        "_extract_text",
        lambda raw: "y" * 300 if b"y" * 10 in raw else "short",
    )

    text, source = paywall.fetch_with_paywall_bypass("https://paywall.example/a")
    assert source == "archive.is"
    assert len(text) >= 180


def test_mirror_urls_match_shortcut_patterns():
    url = "https://news.example/story"
    built = dict((name, fn(url)) for name, fn in paywall.MIRRORS)
    assert built["archive.is"] == f"https://archive.is/newest/{url}"
    assert built["1ft.io"] == f"https://1ft.io/{url}"
    assert built["archive.org"] == f"https://web.archive.org/web/2/{url}"
    assert "removepaywall.com/search?url=" in built["removepaywall.com"]


def test_format_summary_includes_rates():
    paywall.reset_stats()
    paywall._record_article()
    paywall._record_direct(attempt=True, success=True)
    summary = paywall.format_summary()
    assert "Paywall fetch:" in summary
    assert "%" in summary


def test_the_mirrors_are_off_by_default():
    """Measured at 1 success in 35 attempts, so a failed fetch stops at direct."""
    from settings_store import SETTINGS_DEFAULTS

    assert SETTINGS_DEFAULTS["paywall_mirrors_enabled"][2] is False


def test_no_mirror_is_requested_when_they_are_off(monkeypatch, mirrors_off):
    """The point of retiring them: four fewer requests per failed article."""
    paywall.reset_stats()
    tried = []

    def fake_download(url, quiet=False):
        tried.append(url)
        return b"<html><body>short</body></html>"

    monkeypatch.setattr("feed._download_url", fake_download)
    monkeypatch.setattr(paywall, "_extract_text", lambda _: "short")

    text, source = paywall.fetch_with_paywall_bypass("https://paywall.example/a")
    assert (text, source) == ("", None)
    assert tried == ["https://paywall.example/a"], tried
    assert paywall.snapshot_stats()["mirror_attempts"] == 0


def test_a_direct_hit_still_works_with_mirrors_off(monkeypatch, mirrors_off):
    paywall.reset_stats()
    monkeypatch.setattr("feed._download_url",
                        lambda url, quiet=False: b"<html>body</html>")
    monkeypatch.setattr(paywall, "_extract_text", lambda _: "x" * 300)

    text, source = paywall.fetch_with_paywall_bypass("https://example.com/a")
    assert source == "direct" and len(text) == 300
