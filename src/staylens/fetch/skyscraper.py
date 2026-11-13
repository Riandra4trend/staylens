"""Client for a SkyScraper deployment (``POST /api/v1/scrape``): pages rendered by its browser
behind its proxy pool. Optional; used when a plain request meets a bot wall.

Request and response shapes follow skyscraper-api (``ScrapeJobRequest`` / ``ScrapeJobResult``):
200 ``{"job_id", "status": "completed", "result": {...}}``, 408 on timeout, 422 when the job
failed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from staylens.config import SkyScraperConfig, secret
from staylens.errors import BlockedError, FetchError

if TYPE_CHECKING:
    from staylens.fetch.http import Page


class SkyScraperClient:
    def __init__(
        self, cfg: SkyScraperConfig, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.cfg = cfg
        self._client = httpx.Client(
            transport=transport,
            base_url=cfg.base_url.rstrip("/"),
            timeout=cfg.timeout_s + 10,
        )

    def close(self) -> None:
        self._client.close()

    def scrape(self, url: str, *, extract: list[str] | None = None) -> Page:
        from staylens.fetch.http import Page

        body: dict[str, Any] = {
            "url": url,
            "extract": extract or [],
            "include_html": True,
            "wait_ms": self.cfg.wait_ms,
        }
        if self.cfg.geo:
            body["geo"] = self.cfg.geo
        try:
            response = self._client.post(
                "/api/v1/scrape",
                params={"timeout_ms": int(self.cfg.timeout_s * 1000)},
                headers={"X-Api-Key": secret(self.cfg.api_key_env, "SkyScraper")},
                json=body,
            )
        except httpx.HTTPError as exc:
            raise FetchError(f"SkyScraper unreachable: {exc}", url=url) from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise FetchError(
                f"SkyScraper answered HTTP {response.status_code} without JSON", url=url
            ) from exc
        if response.status_code != 200:
            detail = payload.get("error") or payload.get("status") or response.status_code
            raise FetchError(f"SkyScraper job failed: {detail}", url=url)
        result = payload.get("result") or {}
        status = int(result.get("http_status") or 0)
        html = result.get("html") or ""
        if result.get("blocked"):
            raise BlockedError(f"SkyScraper reports the page as blocked: {url}", url=url)
        if status >= 400 or not html:
            raise FetchError(f"SkyScraper got HTTP {status} for {url}", url=url, status=status)
        return Page(
            url=url,
            final_url=str(result.get("final_url") or url),
            status=status,
            html=html,
            via="skyscraper",
        )
