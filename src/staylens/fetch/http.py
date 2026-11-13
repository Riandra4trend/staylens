"""Plain HTTP fetching for property websites and image downloads.

Every request goes through the per-host throttle and circuit breaker. robots.txt is honoured
for page fetches when ``fetch.respect_robots`` is on. Pages that answer with a bot wall can be
retried through a SkyScraper deployment (rendered in its browser) when that is configured.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from staylens.config import AppConfig
from staylens.errors import BlockedError, FetchError
from staylens.fetch.blocks import detect_block
from staylens.fetch.skyscraper import SkyScraperClient
from staylens.fetch.throttle import CircuitBreaker, HostThrottle

log = logging.getLogger(__name__)

RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}
HTML_ACCEPT = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"


@dataclass(frozen=True)
class Page:
    url: str
    final_url: str
    status: int
    html: str
    via: str = "http"


class HttpFetcher:
    def __init__(
        self,
        cfg: AppConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        throttle: HostThrottle | None = None,
        breaker: CircuitBreaker | None = None,
        skyscraper: SkyScraperClient | None = None,
    ) -> None:
        self.cfg = cfg.fetch
        self.user_agent = cfg.http_user_agent
        self.throttle = throttle or HostThrottle(self.cfg.min_interval_s, self.cfg.jitter_s)
        self.breaker = breaker or CircuitBreaker(
            self.cfg.breaker_failures, self.cfg.breaker_cooldown_s
        )
        self._client = httpx.Client(
            transport=transport,
            follow_redirects=True,
            timeout=self.cfg.timeout_s,
            headers={"User-Agent": self.user_agent, "Accept-Language": "en;q=0.9"},
        )
        if skyscraper is None and self.cfg.skyscraper.enabled:
            skyscraper = SkyScraperClient(self.cfg.skyscraper)
        self._skyscraper = skyscraper
        self._robots: dict[str, RobotFileParser | None] = {}

    def close(self) -> None:
        self._client.close()
        if self._skyscraper is not None:
            self._skyscraper.close()

    def __enter__(self) -> HttpFetcher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------ robots.txt

    def allowed_by_robots(self, url: str) -> bool:
        """False only when the site's robots.txt disallows ``url`` for our user agent.
        An unreachable or missing robots.txt allows everything."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            self._robots[origin] = self._load_robots(origin)
        parser = self._robots[origin]
        return True if parser is None else parser.can_fetch(self.user_agent, url)

    def _load_robots(self, origin: str) -> RobotFileParser | None:
        robots_url = f"{origin}/robots.txt"
        try:
            self.throttle.wait(robots_url)
            response = self._client.get(robots_url)
        except httpx.HTTPError:
            return None
        if response.status_code != 200 or "<html" in response.text[:300].lower():
            return None
        parser = RobotFileParser()
        parser.parse(response.text.splitlines())
        return parser

    # ------------------------------------------------------------ pages

    def get(self, url: str, *, check_robots: bool | None = None) -> Page:
        """Fetch an HTML page. Raises BlockedError for bot walls and robots.txt refusals,
        CircuitOpenError while the host is paused, FetchError for everything else."""
        if check_robots is None:
            check_robots = self.cfg.respect_robots
        self.breaker.check(url)
        if check_robots and not self.allowed_by_robots(url):
            raise BlockedError(f"robots.txt disallows {url}", url=url)
        try:
            page = self._get_direct(url)
        except BlockedError:
            self.breaker.record_failure(url)
            if self._skyscraper is None:
                raise
            log.info("direct fetch blocked, retrying through SkyScraper: %s", url)
            page = self._skyscraper.scrape(url)
        except FetchError:
            self.breaker.record_failure(url)
            raise
        self.breaker.record_success(url)
        return page

    def _get_direct(self, url: str) -> Page:
        last: FetchError | None = None
        for attempt in range(self.cfg.max_retries + 1):
            self.throttle.wait(url)
            try:
                response = self._client.get(url, headers={"Accept": HTML_ACCEPT})
            except httpx.HTTPError as exc:
                last = FetchError(f"{type(exc).__name__}: {exc}", url=url)
            else:
                status = response.status_code
                if status in RETRY_STATUSES and attempt < self.cfg.max_retries:
                    last = FetchError(f"HTTP {status}", url=url, status=status)
                else:
                    html = response.text[: self.cfg.max_bytes]
                    reason = detect_block(html, status)
                    if reason is not None:
                        raise BlockedError(f"{reason}: {url}", url=url, status=status)
                    if status >= 400:
                        raise FetchError(f"HTTP {status}: {url}", url=url, status=status)
                    return Page(url=url, final_url=str(response.url), status=status, html=html)
            if attempt < self.cfg.max_retries:
                time.sleep(min(30.0, 2.0 * 2**attempt))
        assert last is not None
        raise last

    # ------------------------------------------------------------ binary downloads

    def download(self, url: str, dest: Path, *, max_bytes: int = 40_000_000) -> int:
        """Stream ``url`` into ``dest`` (written atomically). Returns the byte count."""
        self.breaker.check(url)
        self.throttle.wait(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        size = 0
        try:
            with self._client.stream("GET", url, headers={"Accept": "*/*"}) as response:
                if response.status_code >= 400:
                    raise FetchError(
                        f"HTTP {response.status_code}: {url}", url=url, status=response.status_code
                    )
                with tmp.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise FetchError(f"larger than {max_bytes} bytes: {url}", url=url)
                        handle.write(chunk)
        except httpx.HTTPError as exc:
            tmp.unlink(missing_ok=True)
            self.breaker.record_failure(url)
            raise FetchError(f"{type(exc).__name__}: {exc}", url=url) from exc
        except FetchError:
            tmp.unlink(missing_ok=True)
            self.breaker.record_failure(url)
            raise
        tmp.replace(dest)
        self.breaker.record_success(url)
        return size
