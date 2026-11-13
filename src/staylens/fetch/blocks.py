"""Recognize bot walls, captchas and error shells so they are never parsed as content."""

from __future__ import annotations

import re

MIN_VALID_HTML_LEN = 1024
INTERSTITIAL_MAX_LEN = 60_000
HARD_BLOCK_STATUSES = frozenset({401, 403, 407, 429, 503})

_TITLE = re.compile(r"<title[^>]*>(.*?)</title", re.IGNORECASE | re.DOTALL)

_TITLE_MARKERS: tuple[tuple[str, str], ...] = (
    ("just a moment", "cloudflare challenge page"),
    ("attention required", "cloudflare challenge page"),
    ("access denied", "access denied"),
    ("403 forbidden", "access denied"),
    ("robot check", "robot check"),
    ("are you a robot", "robot check"),
    ("pardon our interruption", "bot wall"),
    ("request unsuccessful", "bot wall"),
)

_BODY_MARKERS: tuple[tuple[str, str], ...] = (
    ("cf-browser-verification", "cloudflare browser verification"),
    ("cf-challenge-running", "cloudflare browser verification"),
    ("px-captcha", "perimeterx captcha"),
    ("captcha-delivery.com", "datadome captcha"),
    ("awswaf.com", "aws waf challenge"),
    ("/.well-known/sgcaptcha/", "siteground captcha"),
    ("our systems have detected unusual traffic", "google unusual-traffic wall"),
    ("/sorry/index", "google unusual-traffic wall"),
    ("h-captcha", "hcaptcha challenge"),
    ("hcaptcha.com", "hcaptcha challenge"),
)


def page_title(html: str) -> str:
    match = _TITLE.search(html)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def detect_block(html: str, status: int = 200) -> str | None:
    """Reason the response is not real content, or None when it looks fine.

    Bot walls are small shells. Full pages legitimately embed the same vendors' scripts
    (Booking.com loads the AWS WAF token SDK on every page, many sites carry a captcha badge),
    so body markers only count on a page below ``INTERSTITIAL_MAX_LEN``. Titles are checked at
    any size: a real page is never titled "Just a moment".
    """
    if status in HARD_BLOCK_STATUSES:
        return f"HTTP {status}"
    lower = html.lower()
    title = page_title(lower)
    for needle, reason in _TITLE_MARKERS:
        if needle in title:
            return reason
    if len(lower) >= INTERSTITIAL_MAX_LEN:
        return None
    for needle, reason in _BODY_MARKERS:
        if needle in lower:
            return reason
    if "captcha" in lower and ("challenge" in lower or "verify" in lower):
        return "captcha challenge"
    return None


def validate_html(html: str, status: int) -> str | None:
    """Reason the page is unusable (error status, too small, blocked), or None."""
    if status >= 400:
        return f"HTTP {status}"
    if len(html) < MIN_VALID_HTML_LEN:
        return "page too small (<1 KB), likely empty or an error shell"
    return detect_block(html, status)
