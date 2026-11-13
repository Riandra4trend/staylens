"""Agoda: search results and property pages read from the JSON the site's own pages request.

Design decisions
- Destination: ``query.location`` goes to the suggestion endpoint behind Agoda's search box
  (``GetUnifiedSuggestResult``). Each suggestion carries the search link the site would open, and
  that link names the destination as ``city=<id>`` or ``area=<id>``; the first such suggestion
  (the site's own best match) wins. Nothing about places is hard-coded.
- Results: the search page is loaded like a visitor would and every ``/graphql/search`` answer
  with a ``citySearch``/``areaSearch`` container is parsed. One page of the site's pager is two
  API pages of 45 properties: the second is requested when the visitor scrolls to the end of
  the list, the next pair when "Next" is pressed. The adapter therefore scrolls once per pager
  page and then presses "Next". The scroll must be gentle: with 2200 px wheel jumps the list
  stayed at its first 10 cards and the second half was never requested, with 800 px steps it
  was. If the scroll brings nothing, "Next" still works, so the search degrades to every
  other API page instead of failing.
- Refreshes: while prices are still being computed (``pricing.isReady`` false) the site asks
  for the same API page again, up to twice more in the captures. Answers are therefore
  told apart by the page number of their request, not by arrival; a refresh fills in prices
  and is no progress. ``ResultCollector`` holds that logic and the stop conditions, apart from
  the browser.
- Filters: accommodation types and star classes are applied by the site through the URL
  parameters its own filter panel writes (``hotelAccom``, ``hotelStarRating``). The type ids are
  Agoda's global enumeration, copied with their labels from the filter panel and mapped to our
  types with ``normalize_property_type``. The site serves two shapes of the result payload,
  one with the type label on each property and one with only the type id; the id is then
  named by the filter panel inside the same answer, or by that table. Every listing is checked
  again locally: the site pads short result pages with unrelated "remaining" properties, and
  the minimum price is checked only locally (a lone ``priceFrom`` parameter was ignored for
  the first API page and emptied the second). Because a strict local filter could otherwise
  walk a whole destination, the search ends after three API pages in a row that add nothing.
  ``query.keywords`` is not used: an Agoda search is a place plus filters.
- Detail: a property page requests two overlapping payloads. ``GetSecondaryData`` has the full
  description; ``propertyDetailsSearch`` (GraphQL) has a short one; both carry the gallery,
  facilities, address and host. Each is parsed on its own and the first non-empty value per
  field wins, so a field one of them stops carrying is still filled from the other. The page
  is read in the language of ``fetch.browser.locale`` because ``detail()`` gets no query.
  Neither payload held a phone number, website or email address of the property on the three
  pages examined (only a sign-in contact form), so those fields stay as they were.
- Photos: of the size variants a payload offers for one image, the one declaring the largest
  width is kept. Agoda's own image host serves the original when the size parameter is absent
  (that is the form the search payload calls "original"; a gallery image measured 2048 px
  wide against 1024 px for the largest sized variant), so the parameter is dropped there.
  Images hosted elsewhere keep the URL the payload gave. The gallery's "Nearby attraction"
  group is left out: those are pictures of beaches and landmarks, not of the property.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from staylens.errors import BlockedError, SourceError
from staylens.fetch.browser import Capture
from staylens.schemas.common import utcnow
from staylens.schemas.leads import Listing, Photo, PropertyType, SearchQuery
from staylens.sources.base import Source, SourceContext
from staylens.sources.common import classify_room, country_code, normalize_property_type

if TYPE_CHECKING:
    from playwright.sync_api import Page

log = logging.getLogger(__name__)

BASE_URL = "https://www.agoda.com"

# The numeric path segments are sent by the site's search box as they are.
_SUGGEST_PATH = "/api/cronos/search/GetUnifiedSuggestResult/3/1/1/0"
_SUGGEST_API = r"/api/cronos/search/GetUnifiedSuggestResult/"
_SEARCH_API = r"/graphql/search"
_SECONDARY_API = r"/api/cronos/property/BelowFoldParams/GetSecondaryData"
_PROPERTY_API = r"/graphql/property"

RESULT_OPERATIONS = ("citySearch", "areaSearch")
_DETAILS_OPERATION = "propertyDetailsSearch"
# Properties the site appends to a short result page although they do not match the filters.
_FILLER_RESULT_TYPE = "RemainingProperty"

_RESPONSE_TIMEOUT_S = 30.0
_LAZY_LOAD_WAIT_S = 6.0
_PRICE_WAIT_S = 8.0
_SUPPLEMENT_WAIT_S = 5.0
_MAX_PAGE_TURNS = 40
_MAX_FRUITLESS_PAGES = 3
_SCROLL_STEP_PX = 800
_MAX_SCROLL_STEPS = 60
_NEXT_BUTTON = "#paginationNext"
_AT_BOTTOM_JS = (
    "() => window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 300"
)

# Agoda's accommodation-type ids with the labels its "Property type" filter shows for them.
ACCOMMODATION_TYPES: dict[int, str] = {
    28: "Villa",
    29: "Apartment/Flat",
    30: "Villa",
    32: "Guesthouse/bed and breakfast",
    33: "Hostel",
    34: "Hotel",
    35: "Motel",
    37: "Resort",
    38: "Ryokan",
    102: "Boat/cruise",
    103: "Entire bungalow",
    105: "Capsule hotel",
    106: "Chalet",
    107: "Country house",
    108: "Homestay",
    109: "Farm stay",
    110: "Holiday park/caravan park",
    111: "Inn",
    112: "Lodge",
    114: "Tent",
    120: "Serviced apartment",
    122: "Resort villa",
    131: "Entire House",
    135: "Bed & Breakfast",
    136: "Cabin",
    138: "Cave House",
    140: "Dome House",
    141: "Guest House",
    145: "Loft",
    147: "Townhouse",
    148: "Treehouse",
}

# Agoda locales that are not "<language>-<language>"; a full locale in the query passes through.
_LOCALES = {
    "en": "en-us",
    "ja": "ja-jp",
    "ko": "ko-kr",
    "zh": "zh-cn",
    "vi": "vi-vn",
    "ms": "ms-my",
    "sv": "sv-se",
    "da": "da-dk",
    "nb": "nb-no",
    "el": "el-gr",
    "cs": "cs-cz",
    "uk": "uk-ua",
    "he": "he-il",
    "ar": "ar-ae",
    "hi": "hi-in",
}

# Facility group that lists what the staff speaks, not what the property has.
_LANGUAGES_FEATURE_GROUP = 12
_ROOM_IMAGE_GROUP = "room"
_NEARBY_IMAGE_GROUP = "nearby"

_SIZE_TOKEN = re.compile(r"[?&]s=(\d+)x|/max(\d+)(?:x\d+)?/")
_AGODA_IMAGE_HOST = re.compile(r"pix\d*\.agoda\.net")
# Query parameters of Agoda's image host that scale (s) and crop (ar) the original.
_RESIZE_PARAMS = frozenset({"s", "ar"})
_BLOCK_TAGS = ("p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr")


# ---------------------------------------------------------------- value helpers


def _dig(data: Any, *path: str | int) -> Any:
    """``data[path[0]][path[1]]...``, or None as soon as a step is missing."""
    for key in path:
        if isinstance(key, int):
            if not isinstance(data, list) or not -len(data) <= key < len(data):
                return None
            data = data[key]
        else:
            if not isinstance(data, dict):
                return None
            data = data.get(key)
    return data


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _count(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number >= 0 else None


def _stars(value: Any) -> float | None:
    """Star class; Agoda sends 0 for unrated properties."""
    number = _number(value)
    return number if number is not None and 0 < number <= 5 else None


def _review_score(score: Any, max_score: Any = None) -> float | None:
    """Guest score on 0-10; Agoda sends 0 when nobody has reviewed the property."""
    number = _number(score)
    scale = _number(max_score) or 10.0
    if number is None or number <= 0 or number > scale:
        return None
    return round(number * 10.0 / scale, 2)


def _coordinates(lat: Any, lng: Any) -> tuple[float, float] | None:
    latitude, longitude = _number(lat), _number(lng)
    if latitude is None or longitude is None or (latitude == 0 and longitude == 0):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return latitude, longitude


def _absolute_url(url: str) -> str:
    if url.startswith("//"):
        return f"https:{url}"
    if url.startswith("/"):
        return f"{BASE_URL}{url}"
    return url


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "location"


def _html_text(html: Any) -> str | None:
    """Plain text of an HTML fragment, paragraphs kept as blank-line separated blocks."""
    if not isinstance(html, str) or not html.strip():
        return None
    soup = BeautifulSoup(html, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.append("\n")
    lines = [" ".join(line.split()) for line in soup.get_text().splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() or None


# ---------------------------------------------------------------- photos


def _declared_width(url: str) -> float:
    match = _SIZE_TOKEN.search(url)
    if match is None:
        return math.inf
    return float(match.group(1) or match.group(2))


def _original_variant(url: str) -> str:
    parts = urlsplit(url)
    if _AGODA_IMAGE_HOST.fullmatch(parts.hostname or "") is None:
        return url
    params = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in _RESIZE_PARAMS
    ]
    return urlunsplit(parts._replace(query=urlencode(params)))


def largest_image_url(urls: Iterable[Any]) -> str | None:
    """The absolute URL of the largest form of one image, given the variants a payload offers
    (``?s=1024x768``, ``/max500/``; no size token = original). On Agoda's own image host the
    widest variant is turned into the original by dropping its size parameter."""
    best: str | None = None
    best_width = -1.0
    for url in urls:
        candidate = _text(url)
        if candidate is None:
            continue
        width = _declared_width(candidate)
        if width > best_width:
            best, best_width = candidate, width
    return _original_variant(_absolute_url(best)) if best is not None else None


def _photo(
    urls: Iterable[Any], caption: Any, category: Any = None, group_id: Any = None
) -> Photo | None:
    if group_id == _NEARBY_IMAGE_GROUP:
        return None
    url = largest_image_url(urls)
    if url is None:
        return None
    caption_text, category_text = _text(caption), _text(category)
    # In the room group the caption is the name of a room type ("Two Bedroom Pool Villa"),
    # which says what is sold, not what the photo shows; the group is the better hint there.
    hints = (caption_text, category_text)
    if group_id == _ROOM_IMAGE_GROUP:
        hints = (category_text, caption_text)
    room = classify_room(hints[0]) or classify_room(hints[1])
    return Photo(url=url, caption=caption_text or category_text, room=room)


def _unique_photos(photos: Iterable[Photo | None]) -> list[Photo]:
    seen: set[str] = set()
    unique: list[Photo] = []
    for photo in photos:
        if photo is not None and photo.url not in seen:
            seen.add(photo.url)
            unique.append(photo)
    return unique


# ---------------------------------------------------------------- destination


@dataclass(frozen=True)
class Destination:
    """A place Agoda can search: ``kind`` is the search-URL parameter that takes ``object_id``."""

    kind: Literal["city", "area"]
    object_id: int
    name: str


def agoda_locale(language: str) -> str:
    """Agoda's locale for a query language: ``en`` -> ``en-us``, ``de`` -> ``de-de``; a full
    locale (``pt-br``, ``en_GB``) is passed through in Agoda's spelling."""
    code = language.strip().lower().replace("_", "-")
    if "-" in code:
        return code
    return _LOCALES.get(code, f"{code}-{code}")


def suggest_url(location: str, language: str) -> str:
    return f"{BASE_URL}{_SUGGEST_PATH}/{agoda_locale(language)}/?searchText={quote(location)}"


def parse_suggestions(payload: Any) -> list[Destination]:
    """Cities and areas among the search-box suggestions, in the site's order. Suggested
    single properties and landmarks are left out."""
    items = _dig(payload, "ViewModelList")
    if not isinstance(items, list):
        raise SourceError("Agoda's suggestion response has no ViewModelList")
    destinations: list[Destination] = []
    for item in items:
        link = _text(_dig(item, "ResultUrl"))
        if link is None:
            continue
        params = parse_qs(urlsplit(link).query)
        for kind in ("city", "area"):
            value = params.get(kind, [""])[0]
            if not value.isdigit():
                continue
            destination = Destination(kind, int(value), _text(_dig(item, "Name")) or value)
            if not any(
                (known.kind, known.object_id) == (kind, destination.object_id)
                for known in destinations
            ):
                destinations.append(destination)
            break
    return destinations


# ---------------------------------------------------------------- search URL and filters


def accommodation_type_ids(property_types: Sequence[PropertyType]) -> list[int]:
    """Agoda's accommodation-type ids for our property types. Empty when one of the wanted
    types has no Agoda counterpart: the site-side filter would then hide matching listings."""
    wanted = set(property_types)
    ids = sorted(
        type_id
        for type_id, label in ACCOMMODATION_TYPES.items()
        if normalize_property_type(label) in wanted
    )
    covered = {normalize_property_type(ACCOMMODATION_TYPES[type_id]) for type_id in ids}
    return ids if covered == wanted else []


def search_url(destination: Destination, query: SearchQuery, *, today: date) -> str:
    checkin = query.checkin or today + timedelta(days=30)
    params: dict[str, str | int] = {
        destination.kind: destination.object_id,
        "checkIn": checkin.isoformat(),
        "los": query.nights,
        "rooms": 1,
        "adults": query.adults,
        "children": 0,
        "locale": agoda_locale(query.language),
        "currency": query.currency.upper(),
    }
    type_ids = accommodation_type_ids(query.property_types)
    if type_ids:
        params["hotelAccom"] = ",".join(str(type_id) for type_id in type_ids)
    # A half-star property may be filed under the class below it, so the site-side filter
    # starts at the floor and `matches_query` does the exact comparison.
    if query.min_stars is not None and query.min_stars >= 1:
        classes = range(5, math.floor(query.min_stars) - 1, -1)
        params["hotelStarRating"] = ",".join(str(stars) for stars in classes)
    return f"{BASE_URL}/search?{urlencode(params, safe=',')}"


def matches_query(listing: Listing, query: SearchQuery) -> bool:
    """The local check behind the site-side filters. A listing without a price (sold out for
    the dates) or without stars cannot show that it reaches a requested minimum."""
    if query.property_types:
        wanted: set[str] = set(query.property_types)
        kind = listing.property_type or "other"
        if kind not in wanted:
            return False
    if query.min_price and (
        listing.price_per_night is None or listing.price_per_night < query.min_price
    ):
        return False
    return not query.min_stars or (
        listing.star_rating is not None and listing.star_rating >= query.min_stars
    )


# ---------------------------------------------------------------- search results


@dataclass(frozen=True)
class SearchPage:
    listings: list[Listing]
    total: int | None
    """Properties matching the site-side filters, as the site counts them."""
    exhausted: bool
    """True when this page ends the results: it is empty or padded with unrelated properties."""
    pending_prices: int = 0
    """Properties whose price the site had not finished computing; it asks again for those."""


def result_operation(payload: Any) -> str | None:
    """Which result operation a ``/graphql/search`` answer belongs to; None for the other
    operations sent to that endpoint (price trends and the like)."""
    data = _dig(payload, "data")
    if not isinstance(data, dict):
        return None
    return next((name for name in RESULT_OPERATIONS if isinstance(data.get(name), dict)), None)


def _price(pricing: Any) -> tuple[float | None, str | None]:
    """Per room per night as the result card shows it: before taxes and fees when the site
    gives that figure, otherwise the all-inclusive one."""
    room = _dig(pricing, "offers", 0, "roomOffers", 0, "room", "pricing", 0)
    per_night = _dig(room, "price", "perRoomPerNight")
    amount = _number(_dig(per_night, "exclusive", "display"))
    if amount is None:
        amount = _number(_dig(per_night, "inclusive", "display"))
    currency = _text(_dig(room, "currency"))
    if amount is None or amount <= 0 or currency is None:
        return None, None
    return amount, currency.upper()


def _type_label(name: Any, type_id: Any, labels: Mapping[int, str]) -> str | None:
    """Agoda's accommodation-type label: the one sent with the property, else the one the same
    answer's filter panel gives for the type id, else the one in ``ACCOMMODATION_TYPES``."""
    label = _text(name)
    if label is not None or isinstance(type_id, bool) or not isinstance(type_id, int):
        return label
    return labels.get(type_id) or ACCOMMODATION_TYPES.get(type_id)


def _panel_type_labels(container: Any) -> dict[int, str]:
    labels: dict[int, str] = {}
    for group in _dig(container, "aggregation", "matrixGroupResults") or []:
        if _dig(group, "matrixGroup") != "AccommodationType":
            continue
        for entry in _dig(group, "matrixItemResults") or []:
            type_id, label = _dig(entry, "id"), _text(_dig(entry, "name"))
            if isinstance(type_id, int) and not isinstance(type_id, bool) and label is not None:
                labels[type_id] = label
    return labels


def parse_search_property(
    item: Any, type_labels: Mapping[int, str] | None = None
) -> Listing | None:
    """One entry of ``properties``; None when it lacks the id, name or page link a listing
    cannot exist without. Everything else is optional. ``type_labels`` are the accommodation
    type names of the answer's filter panel: the site does not always label the property."""
    summary = _dig(item, "content", "informationSummary")
    property_id = _dig(item, "propertyId")
    name = next(
        (
            text
            for key in ("displayName", "localeName", "defaultName")
            if (text := _text(_dig(summary, key))) is not None
        ),
        None,
    )
    link = _text(_dig(summary, "propertyLinks", "propertyPage"))
    has_id = isinstance(property_id, int | str) and not isinstance(property_id, bool)
    if not has_id or not str(property_id).strip() or name is None or link is None:
        return None

    address = _dig(summary, "address")
    area = _text(_dig(address, "area", "name"))
    city = _text(_dig(address, "city", "name"))
    country = _text(_dig(address, "country", "name"))
    coordinates = _coordinates(
        _dig(summary, "geoInfo", "latitude"), _dig(summary, "geoInfo", "longitude")
    )
    reviews = _dig(item, "content", "reviews", "cumulative")
    price, currency = _price(_dig(item, "pricing"))
    images = _dig(item, "content", "images", "hotelImages")
    photos = _unique_photos(
        _photo((_dig(url, "value") for url in _dig(image, "urls") or []), _dig(image, "caption"))
        for image in (images if isinstance(images, list) else [])
    )
    return Listing(
        source="agoda",
        source_id=str(property_id).strip(),
        url=_absolute_url(link),
        name=name,
        property_type=normalize_property_type(
            _type_label(
                _dig(summary, "accommodation", "accommodationName"),
                _dig(summary, "accommodationType"),
                type_labels or {},
            )
        ),
        # The result payload has no street address; this is the locality line of the card.
        address=", ".join(part for part in (area, city, country) if part) or None,
        city=city,
        country_code=country_code(_text(_dig(address, "countryCode"))) or country_code(country),
        lat=coordinates[0] if coordinates else None,
        lng=coordinates[1] if coordinates else None,
        star_rating=_stars(_dig(summary, "rating")),
        review_score=_review_score(_dig(reviews, "score")),
        review_count=_count(_dig(reviews, "reviewCount")),
        price_per_night=price,
        currency=currency,
        photos=photos,
    )


def parse_search_response(payload: Any) -> SearchPage:
    """Listings of one ``citySearch``/``areaSearch`` answer."""
    operation = result_operation(payload)
    if operation is None:
        raise SourceError("Agoda's search response has neither data.citySearch nor data.areaSearch")
    container = payload["data"][operation]
    properties = container.get("properties")
    if not isinstance(properties, list):
        raise SourceError(f"Agoda's {operation} response has no properties list")
    type_labels = _panel_type_labels(container)
    listings: list[Listing] = []
    filler = unreadable = pending = 0
    for item in properties:
        if _dig(item, "propertyResultType") == _FILLER_RESULT_TYPE:
            filler += 1
            continue
        listing = parse_search_property(item, type_labels)
        if listing is None:
            unreadable += 1
            continue
        listings.append(listing)
        if _dig(item, "pricing", "isReady") is False:
            pending += 1
    if unreadable:
        if not listings:
            raise SourceError(
                f"none of the {unreadable} properties in Agoda's {operation} response has "
                "propertyId, a name and content.informationSummary.propertyLinks.propertyPage"
            )
        log.warning("agoda: %d result(s) without id, name or page link were skipped", unreadable)
    return SearchPage(
        listings=listings,
        total=_count(_dig(container, "searchResult", "searchInfo", "totalFilteredHotels")),
        exhausted=filler > 0 or not listings,
        pending_prices=pending,
    )


def request_page_number(post_data: str | None) -> int | None:
    """The API page a search request asked for, read from its GraphQL variables. The site asks
    for the same page again while prices are being computed, so the number, not the order of
    arrival, says whether an answer is a new page."""
    if not post_data:
        return None
    try:
        body = json.loads(post_data)
    except ValueError:
        return None
    variables = _dig(body, "variables")
    for request in variables.values() if isinstance(variables, dict) else ():
        number = _dig(request, "searchRequest", "page", "pageNumber")
        if isinstance(number, int) and not isinstance(number, bool):
            return number
    return None


class ResultCollector:
    """Accumulates the answers of one search and decides when it is over.

    ``add`` takes every result answer with the API page number of its request. An answer for a
    page already seen is a refresh of that page: it may add listings and fill in prices but is
    no progress. The search is ``done`` when the limit is reached, a page ends the results,
    a page repeats only known properties, or ``_MAX_FRUITLESS_PAGES`` pages in a row add
    nothing the query accepts (a strict local filter must not walk the whole destination).
    """

    def __init__(self, query: SearchQuery) -> None:
        self.query = query
        self.done = False
        self.pending_prices = 0
        self._found: dict[str, Listing] = {}
        self._seen_ids: set[str] = set()
        self._pages: set[int] = set()
        self._newest_page = 0
        self._fruitless = 0

    def is_new_page(self, page_number: int | None) -> bool:
        return page_number is None or page_number not in self._pages

    def add(self, page_number: int | None, payload: Any) -> SearchPage:
        result = parse_search_response(payload)
        is_new = self.is_new_page(page_number)
        number = page_number if page_number is not None else self._newest_page + 1
        self._pages.add(number)
        if is_new and not self._found:
            self._check_type_filter(result)
        new_ids = {listing.source_id for listing in result.listings} - self._seen_ids
        self._seen_ids |= new_ids
        kept_before = len(self._found)
        for listing in result.listings:
            if not matches_query(listing, self.query):
                continue
            known = self._found.get(listing.source_id)
            if known is None or (known.price_per_night is None and listing.price_per_night):
                self._found[listing.source_id] = listing
        if number >= self._newest_page:
            self._newest_page = number
            self.pending_prices = result.pending_prices
        if is_new:
            self._fruitless = 0 if len(self._found) > kept_before else self._fruitless + 1
            if result.exhausted or not new_ids or self._fruitless >= _MAX_FRUITLESS_PAGES:
                self.done = True
        if len(self._found) >= self.query.limit:
            self.done = True
        return result

    def _check_type_filter(self, result: SearchPage) -> None:
        """With the site filtering by accommodation type, a page on which no property is of a
        wanted type means the type labels are no longer understood, not that nothing matches."""
        wanted = set(self.query.property_types)
        if not accommodation_type_ids(self.query.property_types) or not result.listings:
            return
        if not any(listing.property_type in wanted for listing in result.listings):
            raise SourceError(
                f"Agoda returned {len(result.listings)} properties for the accommodation types "
                f"{sorted(wanted)}, but none of them could be recognised as one of those types"
            )

    @property
    def kept(self) -> int:
        return len(self._found)

    def listings(self) -> list[Listing]:
        return list(self._found.values())[: self.query.limit]


# ---------------------------------------------------------------- property detail


@dataclass(frozen=True)
class PropertyDetail:
    """What one property-page payload says about the property; None/empty = not said."""

    property_id: str | None = None
    property_type: PropertyType | None = None
    address: str | None = None
    city: str | None = None
    country_code: str | None = None
    coordinates: tuple[float, float] | None = None
    star_rating: float | None = None
    review_score: float | None = None
    review_count: int | None = None
    description: str | None = None
    amenities: list[str] = field(default_factory=list)
    photos: list[Photo] = field(default_factory=list)
    host_name: str | None = None


def _property_id(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    return str(value).strip() or None


def _amenities(groups: Any, features_key: str, name_key: str) -> list[str]:
    names: list[str] = []
    for group in groups if isinstance(groups, list) else []:
        if _dig(group, "id") == _LANGUAGES_FEATURE_GROUP:
            continue
        for feature in _dig(group, features_key) or []:
            name = _text(_dig(feature, name_key))
            if name is not None and _dig(feature, "available") is not False and name not in names:
                names.append(name)
    return names


def parse_secondary_data(payload: Any) -> PropertyDetail:
    """The ``GetSecondaryData`` answer of a property page."""
    info = _dig(payload, "hotelInfo")
    if not isinstance(info, dict):
        raise SourceError("Agoda's GetSecondaryData response has no hotelInfo object")
    address = _dig(info, "address")
    images = _dig(payload, "mosaicInitData", "images")
    photos = _unique_photos(
        _photo(
            (value for key, value in image.items() if key.startswith("location")),
            image.get("title"),
            image.get("group"),
            image.get("groupId"),
        )
        for image in (images if isinstance(images, list) else [])
        if isinstance(image, dict)
    )
    return PropertyDetail(
        property_id=_property_id(_dig(payload, "hotelId")),
        property_type=normalize_property_type(_text(_dig(info, "accommodationType"))),
        address=_text(_dig(address, "full")) or _text(_dig(address, "address")),
        city=_text(_dig(address, "cityName")),
        country_code=country_code(_text(_dig(address, "countryName"))),
        coordinates=_coordinates(
            _dig(payload, "mapParams", "latlng", 0), _dig(payload, "mapParams", "latlng", 1)
        ),
        star_rating=_stars(_dig(info, "starRating", "value")),
        review_score=_review_score(_dig(payload, "reviews", "score")),
        review_count=_count(_dig(payload, "reviews", "reviewsCount")),
        description=_html_text(_dig(payload, "aboutHotel", "hotelDesc", "overview")),
        amenities=_amenities(_dig(payload, "aboutHotel", "featureGroups"), "feature", "name"),
        photos=photos,
        host_name=_text(_dig(payload, "aboutHotel", "hostProfile", "displayName")),
    )


def parse_property_details(payload: Any) -> PropertyDetail:
    """The GraphQL ``propertyDetailsSearch`` answer of a property page."""
    content = _dig(payload, "data", _DETAILS_OPERATION, "propertyDetails", 0, "contentDetail")
    if not isinstance(content, dict):
        raise SourceError(
            f"Agoda's property response has no data.{_DETAILS_OPERATION}"
            ".propertyDetails[0].contentDetail"
        )
    summary = _dig(content, "contentSummary")
    address = _dig(summary, "address")
    country = _text(_dig(address, "country", "name"))
    street = [_text(_dig(address, key)) for key in ("address1", "address2")]
    locality = [_text(_dig(address, key, "name")) for key in ("area", "city")]
    address_parts = [*street, *locality, country, _text(_dig(address, "postalCode"))]
    reviews = _dig(content, "contentReviewScore", "combinedReviewScore", "cumulative")
    images = _dig(content, "contentImages", "hotelImages")
    photos = _unique_photos(
        _photo(
            (_dig(url, "value") for url in _dig(image, "urls") or []),
            _dig(image, "caption"),
            _dig(image, "group"),
            _dig(image, "groupId"),
        )
        for image in (images if isinstance(images, list) else [])
    )
    return PropertyDetail(
        property_id=_property_id(_dig(content, "propertyId")),
        property_type=normalize_property_type(
            _type_label(
                _dig(summary, "accommodation", "accommodationName"),
                _dig(summary, "accommodation", "accommodationType"),
                {},
            )
        ),
        address=", ".join(part for part in address_parts if part) if any(street) else None,
        city=locality[1],
        country_code=country_code(_text(_dig(address, "countryCode"))) or country_code(country),
        coordinates=_coordinates(
            _dig(summary, "geoInfo", "latitude"), _dig(summary, "geoInfo", "longitude")
        ),
        star_rating=_stars(_dig(summary, "rating")),
        review_score=_review_score(_dig(reviews, "score"), _dig(reviews, "maxScore")),
        review_count=_count(_dig(reviews, "reviewCount")),
        description=_html_text(_dig(content, "contentInformation", "description", "short")),
        amenities=_amenities(
            _dig(content, "contentFeatures", "featureGroups"), "features", "featureName"
        ),
        photos=photos,
        host_name=_text(_dig(content, "hostProfile", "displayName")),
    )


_DETAIL_FIELDS = (
    "property_type",
    "address",
    "city",
    "country_code",
    "star_rating",
    "review_score",
    "review_count",
    "description",
    "host_name",
)


def merge_detail(listing: Listing, details: Sequence[PropertyDetail]) -> Listing:
    """``listing`` with its detail page read. ``details`` are in order of preference: per field
    the first payload that says something wins, and what none of them says stays as the search
    found it. The gallery is taken from the payload that lists the most photos."""
    for detail in details:
        if detail.property_id is not None and detail.property_id != listing.source_id:
            raise SourceError(
                f"Agoda's property page answered for property {detail.property_id}, "
                f"not for {listing.source_id} ({listing.url})"
            )
    updates: dict[str, Any] = {}
    for name in _DETAIL_FIELDS:
        value = next((v for d in details if (v := getattr(d, name)) is not None), None)
        if value is not None:
            updates[name] = value
    coordinates = next((d.coordinates for d in details if d.coordinates is not None), None)
    if coordinates is not None:
        updates["lat"], updates["lng"] = coordinates
    amenities = next((d.amenities for d in details if d.amenities), None)
    if amenities:
        updates["amenities"] = amenities
    photos = max((d.photos for d in details), key=len, default=[])
    if photos:
        updates["photos"] = photos
    return Listing.model_validate(
        {**listing.model_dump(), **updates, "detail_fetched": True, "scraped_at": utcnow()}
    )


def property_url(url: str, locale: str) -> str:
    """The listing's page with the language pinned, whatever query the stored URL has."""
    parts = urlsplit(url)
    params = [(key, value) for key, value in parse_qsl(parts.query) if key != "locale"]
    return urlunsplit(parts._replace(query=urlencode([*params, ("locale", locale)])))


# ---------------------------------------------------------------- browser driving


@dataclass
class _ResultFeed:
    """The search answers captured on the result page, handed to the collector once each."""

    ctx: SourceContext
    capture: Capture
    collector: ResultCollector
    raw_prefix: str
    cursor: int = 0
    saved: int = 0

    def new_page_waiting(self) -> bool:
        """True when an answer for an API page the collector has not seen yet has arrived."""
        return any(
            result_operation(item.data) is not None
            and self.collector.is_new_page(request_page_number(item.post_data))
            for item in self.capture.items[self.cursor :]
        )

    def drain(self) -> None:
        items = self.capture.items[self.cursor :]
        self.cursor += len(items)
        for item in items:
            if result_operation(item.data) is None:
                continue
            self.saved += 1
            self.ctx.save_raw(f"{self.raw_prefix}_{self.saved:02d}.json", item.data)
            number = request_page_number(item.post_data)
            result = self.collector.add(number, item.data)
            log.info(
                "agoda: API page %s: %d properties, %d kept so far (site total %s)",
                number,
                len(result.listings),
                self.collector.kept,
                result.total,
            )


def _wait_for_page(page: Page, feed: _ResultFeed, timeout_s: float) -> bool:
    """Wait until an answer for a new API page arrived; False on timeout."""
    waited = 0.0
    while not feed.new_page_waiting():
        if waited >= timeout_s:
            return False
        page.wait_for_timeout(250)
        waited += 0.25
    return True


class AgodaSource(Source):
    name = "agoda"

    # ------------------------------------------------------------ search

    def search(self, query: SearchQuery, ctx: SourceContext) -> list[Listing]:
        page = ctx.browser.new_page()
        try:
            destination = self._resolve(query, ctx, page)
            url = search_url(destination, query, today=date.today())
            log.info("agoda: searching %s %d (%s)", destination.kind, destination.object_id, url)
            return self._collect(url, query, ctx, page)
        finally:
            page.close()

    def _resolve(self, query: SearchQuery, ctx: SourceContext, page: Page) -> Destination:
        url = suggest_url(query.location, query.language)
        with ctx.browser.capture_json(page, _SUGGEST_API) as capture:
            ctx.browser.goto(page, url)
            answers = capture.wait(1, _RESPONSE_TIMEOUT_S)
        if not answers:
            raise SourceError(f"Agoda's destination suggestions did not answer with JSON: {url}")
        ctx.save_raw(f"suggest_{_slug(query.location)}.json", answers[0].data)
        destinations = parse_suggestions(answers[0].data)
        if not destinations:
            raise SourceError(f"Agoda suggests no city or area for {query.location!r}")
        return destinations[0]

    def _collect(
        self, url: str, query: SearchQuery, ctx: SourceContext, page: Page
    ) -> list[Listing]:
        collector = ResultCollector(query)
        # Whether the scroll-loaded half of the current pager page was already asked for.
        scrolled = False
        with ctx.browser.capture_json(page, _SEARCH_API) as capture:
            feed = _ResultFeed(ctx, capture, collector, f"search_{_slug(query.location)}")
            ctx.browser.goto(page, url)
            self._await_page(ctx, page, feed, "opening the result page")
            for _ in range(_MAX_PAGE_TURNS):
                feed.drain()
                # The site asks again by itself for a page whose prices were not ready.
                waited = 0.0
                while collector.pending_prices and waited < _PRICE_WAIT_S:
                    page.wait_for_timeout(500)
                    waited += 0.5
                    feed.drain()
                if collector.done:
                    break
                if not scrolled and self._scroll_for_more(ctx, page, feed):
                    scrolled = True
                elif self._press_next(ctx, page, feed):
                    scrolled = False
                else:
                    break
        return collector.listings()

    def _await_page(self, ctx: SourceContext, page: Page, feed: _ResultFeed, action: str) -> None:
        if _wait_for_page(page, feed, _RESPONSE_TIMEOUT_S):
            return
        reason = ctx.browser.block_reason(page)
        if reason is not None:
            raise BlockedError(f"{reason}: {page.url}", url=page.url)
        raise SourceError(
            f"Agoda sent no {'/'.join(RESULT_OPERATIONS)} response within "
            f"{_RESPONSE_TIMEOUT_S:.0f}s after {action}: {page.url}"
        )

    def _scroll_for_more(self, ctx: SourceContext, page: Page, feed: _ResultFeed) -> bool:
        """Scroll the result list to its end, where the site requests the second half of the
        current pager page. False when the end is reached and nothing was requested."""
        viewport = ctx.cfg.fetch.browser
        # The wheel scrolls whatever is under the pointer; the filter column scrolls on its own.
        page.mouse.move(viewport.viewport_width / 2, viewport.viewport_height / 2)
        for _ in range(_MAX_SCROLL_STEPS):
            ctx.browser.scroll(page, steps=1, pixels=_SCROLL_STEP_PX)
            if feed.new_page_waiting():
                return True
            if page.evaluate(_AT_BOTTOM_JS):
                if _wait_for_page(page, feed, _LAZY_LOAD_WAIT_S):
                    return True
                # The page grows while cards render; only a bottom that stays one is the end.
                if page.evaluate(_AT_BOTTOM_JS):
                    return False
        return False

    def _press_next(self, ctx: SourceContext, page: Page, feed: _ResultFeed) -> bool:
        from playwright.sync_api import Error

        button = page.locator(_NEXT_BUTTON)
        try:
            if button.count() == 0 or not button.first.is_enabled():
                return False
            button.first.scroll_into_view_if_needed()
            ctx.browser.throttle.wait(page.url)
            ctx.browser.pause(page)
            button.first.click()
        except Error as exc:
            raise SourceError(
                f"could not press Agoda's next-page button: {str(exc).splitlines()[0]}"
            ) from exc
        self._await_page(ctx, page, feed, "pressing Next")
        return True

    # ------------------------------------------------------------ detail

    def detail(self, listing: Listing, ctx: SourceContext) -> Listing:
        url = property_url(listing.url, agoda_locale(ctx.cfg.fetch.browser.locale))
        page = ctx.browser.new_page()
        try:
            with (
                ctx.browser.capture_json(page, _SECONDARY_API) as secondary,
                ctx.browser.capture_json(page, _PROPERTY_API) as graphql,
            ):
                ctx.browser.goto(page, url)
                waited = 0.0
                while waited < _RESPONSE_TIMEOUT_S and not secondary.items:
                    page.wait_for_timeout(250)
                    waited += 0.25
                # The GraphQL answer normally comes first; give it a moment when it has not.
                waited = 0.0
                while waited < _SUPPLEMENT_WAIT_S and not self._details_payloads(graphql):
                    page.wait_for_timeout(250)
                    waited += 0.25
                secondary_payloads = [item.data for item in secondary.items]
                details_payloads = self._details_payloads(graphql)
            if not secondary_payloads and not details_payloads:
                reason = ctx.browser.block_reason(page)
                if reason is not None:
                    raise BlockedError(f"{reason}: {url}", url=url)
                raise SourceError(
                    f"Agoda's property page requested neither GetSecondaryData nor "
                    f"{_DETAILS_OPERATION} within {_RESPONSE_TIMEOUT_S:.0f}s: {url}"
                )
        finally:
            page.close()
        details: list[PropertyDetail] = []
        if secondary_payloads:
            ctx.save_raw(f"property_{listing.source_id}_secondary.json", secondary_payloads[0])
            details.append(parse_secondary_data(secondary_payloads[0]))
        if details_payloads:
            ctx.save_raw(f"property_{listing.source_id}_details.json", details_payloads[0])
            details.append(parse_property_details(details_payloads[0]))
        return merge_detail(listing, details)

    @staticmethod
    def _details_payloads(capture: Capture) -> list[Any]:
        return [
            item.data
            for item in capture.items
            if isinstance(_dig(item.data, "data", _DETAILS_OPERATION), dict)
        ]
