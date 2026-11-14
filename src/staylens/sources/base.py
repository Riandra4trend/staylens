"""Source adapters: one class per site, all emitting normalized ``Listing`` objects.

An adapter has two halves. The driving half loads pages in the shared browser session and
collects what the site's own API returns. The parsing half is pure functions from captured
JSON/HTML to ``Listing`` and is what the fixture tests cover, so a site change shows up as a
failing parser test with a recorded example next to it.
"""

from __future__ import annotations

import importlib
import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Protocol, runtime_checkable

from staylens.config import AppConfig
from staylens.errors import ConfigError
from staylens.fetch.browser import BrowserSession
from staylens.fetch.http import HttpFetcher
from staylens.schemas.leads import Listing, SearchQuery, SourceName


@dataclass
class SourceContext:
    cfg: AppConfig
    browser: BrowserSession
    http: HttpFetcher
    raw_dir: Path

    def save_raw(self, name: str, data: Any) -> Path:
        """Keep a captured payload under <workspace>/raw/<source>/ for debugging and fixtures.
        ``data`` is written as JSON unless it is already text."""
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
        path = self.raw_dir / safe
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path


class Source(ABC):
    name: ClassVar[SourceName]

    @abstractmethod
    def search(self, query: SearchQuery, ctx: SourceContext) -> list[Listing]:
        """Listings matching ``query``, at most ``query.limit``, summary data only.
        Raises SourceError when the site no longer exposes what the adapter reads."""

    @abstractmethod
    def detail(self, listing: Listing, ctx: SourceContext) -> Listing:
        """The same listing with its detail page read: photos, description, amenities and any
        contact data the page shows. Sets ``detail_fetched``."""

    def listing_for_url(self, url: str) -> Listing | None:
        """The listing behind one property page address of this site, with only its id and
        canonical address known (``detail`` reads the rest). None when ``url`` is not such a
        page, or when the site's addresses do not carry the id its pages are checked against."""
        return None


@runtime_checkable
class PlaceFinder(Protocol):
    """Sources that can look one named property up (used to find its own website)."""

    def find_place(self, name: str, near: str, ctx: SourceContext) -> Listing | None: ...


_REGISTRY: dict[str, str] = {
    "agoda": "staylens.sources.agoda:AgodaSource",
    "booking": "staylens.sources.booking:BookingSource",
    "airbnb": "staylens.sources.airbnb:AirbnbSource",
    "google_maps": "staylens.sources.google_maps:GoogleMapsSource",
}

SOURCE_ALIASES = {"maps": "google_maps", "gmaps": "google_maps", "booking.com": "booking"}


def source_names() -> list[str]:
    return list(_REGISTRY)


def get_source(name: str) -> Source:
    key = SOURCE_ALIASES.get(name.lower(), name.lower())
    target = _REGISTRY.get(key)
    if target is None:
        raise ConfigError(f"unknown source {name!r}; choose from {', '.join(_REGISTRY)}")
    module_name, _, class_name = target.partition(":")
    source = getattr(importlib.import_module(module_name), class_name)()
    assert isinstance(source, Source)
    return source


def listing_for_url(url: str) -> Listing | None:
    """The listing behind ``url`` according to the first source that recognises it."""
    for name in _REGISTRY:
        listing = get_source(name).listing_for_url(url)
        if listing is not None:
            return listing
    return None
