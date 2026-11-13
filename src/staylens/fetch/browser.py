"""A real, installed browser driven through Playwright.

OTA and map pages build themselves from JSON APIs, so the dependable way to read them is to
load the page like a visitor and keep the API responses the page itself requests
(``capture_json``), instead of scraping rendered markup. The session uses the system Chrome or
Edge, one page at a time, at the same per-host pace as plain HTTP requests.
"""

from __future__ import annotations

import logging
import random
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from staylens.config import AppConfig
from staylens.errors import BlockedError, FetchError, ToolNotFoundError
from staylens.fetch.blocks import HARD_BLOCK_STATUSES, detect_block
from staylens.fetch.throttle import CircuitBreaker, HostThrottle

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Frame, Page, Playwright, Response

log = logging.getLogger(__name__)

CHALLENGE_GRACE_S = 15.0


def _url_matcher(match: Callable[[str], bool] | str) -> Callable[[str], bool]:
    if not isinstance(match, str):
        return match
    pattern = re.compile(match)
    return lambda url: pattern.search(url) is not None


@dataclass(frozen=True)
class CapturedResponse:
    url: str
    status: int
    data: Any
    post_data: str | None


@dataclass
class Capture:
    """JSON responses collected while a ``capture_json`` block is open."""

    page: Page
    items: list[CapturedResponse] = field(default_factory=list)

    def wait(self, count: int = 1, timeout_s: float = 30.0) -> list[CapturedResponse]:
        """Wait until at least ``count`` responses arrived. Returns what is there on timeout."""
        waited = 0.0
        while len(self.items) < count and waited < timeout_s:
            self.page.wait_for_timeout(250)
            waited += 0.25
        return list(self.items)


class BrowserSession:
    """Context manager owning one browser. ``profile_dir`` makes it persistent (cookies and
    sign-ins survive), which the assisted OTA messaging flow needs."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        profile_dir: Path | None = None,
        headless: bool | None = None,
        throttle: HostThrottle | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.cfg = cfg.fetch.browser
        self.profile_dir = profile_dir
        self.headless = self.cfg.headless if headless is None else headless
        self.throttle = throttle or HostThrottle(cfg.fetch.min_interval_s, cfg.fetch.jitter_s)
        self.breaker = breaker or CircuitBreaker(
            cfg.fetch.breaker_failures, cfg.fetch.breaker_cooldown_s
        )
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None

    # ------------------------------------------------------------ lifecycle

    def __enter__(self) -> BrowserSession:
        from playwright.sync_api import Error, sync_playwright

        self._playwright = sync_playwright().start()
        channel = None if self.cfg.channel == "chromium" else self.cfg.channel
        options: dict[str, Any] = {
            "locale": self.cfg.locale,
            "viewport": {"width": self.cfg.viewport_width, "height": self.cfg.viewport_height},
        }
        try:
            if self.profile_dir is not None:
                self.profile_dir.mkdir(parents=True, exist_ok=True)
                self._context = self._playwright.chromium.launch_persistent_context(
                    str(self.profile_dir), channel=channel, headless=self.headless, **options
                )
            else:
                browser = self._playwright.chromium.launch(channel=channel, headless=self.headless)
                self._context = browser.new_context(**options)
        except Error as exc:
            self._playwright.stop()
            self._playwright = None
            raise ToolNotFoundError(
                f"cannot start the {self.cfg.channel!r} browser ({str(exc).splitlines()[0]}); "
                "install Google Chrome or set fetch.browser.channel"
            ) from exc
        self._context.set_default_navigation_timeout(self.cfg.nav_timeout_s * 1000)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:  # the window may already be closed by hand
                log.debug("browser context was already closed", exc_info=True)
            self._context = None
        if self._playwright is not None:
            self._playwright.stop()
            self._playwright = None

    @property
    def context(self) -> BrowserContext:
        if self._context is None:
            raise RuntimeError("BrowserSession is not open; use it as a context manager")
        return self._context

    def new_page(self) -> Page:
        return self.context.new_page()

    # ------------------------------------------------------------ navigation

    def goto(self, page: Page, url: str, *, wait_until: str = "domcontentloaded") -> None:
        """Navigate at the per-host pace. Raises BlockedError for bot walls, FetchError for
        failed navigations; both count against the host's circuit breaker.

        Silent browser challenges (an AWS WAF token check, a Cloudflare managed challenge)
        finish by themselves in a real browser within seconds and then load the page, so a
        page that looks blocked gets ``CHALLENGE_GRACE_S`` to move on before it is called
        blocked. Interactive captchas never move on; nothing here solves them.
        """
        from playwright.sync_api import Error

        self.breaker.check(url)
        self.throttle.wait(url)
        navigations = 0

        def on_navigated(frame: Frame) -> None:
            nonlocal navigations
            if frame == page.main_frame:
                navigations += 1

        page.on("framenavigated", on_navigated)
        try:
            try:
                response = page.goto(url, wait_until=wait_until)  # type: ignore[arg-type]
            except Error as exc:
                self.breaker.record_failure(url)
                raise FetchError(f"navigation failed: {str(exc).splitlines()[0]}", url=url) from exc
            status = response.status if response is not None else 200
            reason = self.block_reason(page, status)
            if reason is not None:
                baseline, waited = navigations, 0.0
                while reason is not None and waited < CHALLENGE_GRACE_S:
                    page.wait_for_timeout(1500)
                    waited += 1.5
                    # An error status stays an error until the browser loads a new document.
                    if status in HARD_BLOCK_STATUSES and navigations == baseline:
                        continue
                    reason = self.block_reason(page)
                if reason is None:
                    status = 200
        finally:
            page.remove_listener("framenavigated", on_navigated)
        if reason is not None:
            self.breaker.record_failure(url)
            raise BlockedError(f"{reason}: {url}", url=url, status=status)
        if status >= 400:
            self.breaker.record_failure(url)
            raise FetchError(f"HTTP {status}: {url}", url=url, status=status)
        self.breaker.record_success(url)

    @staticmethod
    def block_reason(page: Page, status: int = 200) -> str | None:
        """Why the page currently shown is a bot wall, or None."""
        try:
            return detect_block(page.content(), status)
        except Exception:  # the page navigated away mid-read
            return None

    @contextmanager
    def capture_json(self, page: Page, match: Callable[[str], bool] | str) -> Iterator[Capture]:
        """Collect JSON responses whose URL satisfies ``match`` (a predicate, or a regular
        expression searched in the URL) for as long as the block is open."""
        predicate = _url_matcher(match)
        capture = Capture(page)

        def on_response(response: Response) -> None:
            if not predicate(response.url):
                return
            try:
                data = response.json()
            except Exception:  # redirects, aborted requests and non-JSON bodies
                return
            capture.items.append(
                CapturedResponse(
                    url=response.url,
                    status=response.status,
                    data=data,
                    post_data=response.request.post_data,
                )
            )

        page.on("response", on_response)
        try:
            yield capture
        finally:
            page.remove_listener("response", on_response)

    # ------------------------------------------------------------ human-paced helpers

    @staticmethod
    def pause(page: Page, min_s: float = 0.6, max_s: float = 1.8) -> None:
        page.wait_for_timeout(int(1000 * random.uniform(min_s, max_s)))

    def scroll(self, page: Page, *, steps: int = 4, pixels: int = 2200) -> None:
        """Scroll down in steps so lazily loaded results and images are requested."""
        for _ in range(steps):
            page.mouse.wheel(0, pixels)
            self.pause(page, 0.7, 1.5)
