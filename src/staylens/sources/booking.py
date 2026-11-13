"""Booking.com adapter: search results and property pages read from the page's own data.

What is read, and why that (observed with a visible, unmodified Chrome):

* Both page kinds are server-rendered with an Apollo cache embedded as
  ``<script type="application/json" data-capla-store-data="apollo">``. That JSON is the most
  stable public data on the page: class names are hashed and change per release, the cache
  keeps Booking's GraphQL field names. The first batch of search results comes from it.
* Further search results are loaded by the page itself: it posts a ``FullSearch`` GraphQL
  query to ``/dml/graphql`` when the end of the list scrolls into view (twice), then behind a
  "load more" button. The adapter scrolls like a visitor and keeps those responses
  (``capture_json``). A ``&offset=`` URL parameter is ignored by the server-rendered page, so
  there is no second way to page. The cache stores fields under their schema names
  (``reviews.totalScore``) while GraphQL responses use the query's aliases
  (``reviewScore.score``); the parser accepts both spellings. The server-rendered batch and
  the GraphQL batches are not always ranked alike, so later batches can repeat properties of
  the first one (the page drops such cards too): a search that reads every batch can end
  with fewer distinct listings than the total Booking reports.
* The property-type filter is the URL parameter ``nflt=ht_id=<id>[;ht_id=<id>...]``, read
  from the address bar after ticking the filter once and from the filter options in the
  payload (``urlId``). The ids and their English labels in ``ACCOMMODATION_TYPES`` were
  read from the options of a Mykonos and a Bali search. Booking's filter means "sells
  units of this type": a villa search also returns a few hotels and condo hotels that offer
  villas. They are kept, with their own ``property_type``. The payload names the filters it
  applied; should Booking ever ignore the parameter, results are filtered by type here.
* ``source_id`` is Booking's numeric hotel id, not the page slug: the slug is frozen at
  listing time and no longer follows the name (``florindas-studio-mykono-town`` is today "My
  White Studio Mykono Town"), and the id is what every payload keys the property by. The
  slug lives on in ``url``.
* Photos: payloads carry one signed image URL per size (``square600`` in search results,
  up to ``max1024x768`` on property pages). The size is a path segment and the CDN serves
  every size for the same signature; ``max1280x900`` is the largest one the property page
  itself points at (its lightbox ``highres_url``), so every photo URL is emitted at that
  size, uncropped.
* Photo captions are Booking's generated alt texts ("a pool with chairs at <name> in
  <city>"). The property name is cut off before the caption is classified, otherwise every
  photo of a "... Pool Villa" would be filed under pool.
* Contact data: the pages show no phone, website or email before a booking ("After booking,
  all of the property's details, including telephone and address, are provided"). The
  embedded cache does carry a trader's email and phone (``legalInfo.traderInfo``) that the
  page did not render for our visitor; the adapter leaves it alone on purpose. The host
  name is taken only when the page renders its host block.
* ``star_rating`` is Booking's property rating whichever symbol it is drawn with: official
  hotel stars or the 1-5 quality tiles Booking awards to homes and apartments.
* ``SearchQuery.keywords`` has no counterpart: Booking's search box takes a destination.
  ``min_price`` and ``min_stars`` are applied to the parsed listings.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup

from staylens.errors import BlockedError, SourceError
from staylens.fetch.browser import Capture
from staylens.schemas.common import utcnow
from staylens.schemas.leads import Listing, Photo, PropertyType, SearchQuery
from staylens.sources.base import Source, SourceContext
from staylens.sources.common import (
    classify_room,
    country_code,
    country_code_from_address,
    normalize_property_type,
)

if TYPE_CHECKING:
    from playwright.sync_api import Page

log = logging.getLogger(__name__)

BASE_URL = "https://www.booking.com"
IMAGE_HOST = "https://cf.bstatic.com"
_PHOTO_BOX = (1280, 900)
LARGEST_PHOTO_SIZE = f"max{_PHOTO_BOX[0]}x{_PHOTO_BOX[1]}"
DEFAULT_LEAD_DAYS = 30

# Accommodation type id -> the label Booking's en-us filter shows for it.
ACCOMMODATION_TYPES: dict[int, str] = {
    201: "Apartments",
    203: "Hostels",
    204: "Hotels",
    205: "Motels",
    206: "Resorts",
    208: "Bed and Breakfasts",
    210: "Farm Stays",
    212: "Resort Villages",
    213: "Villas",
    214: "Campgrounds",
    215: "Boats",
    216: "Guesthouses",
    219: "Condo Hotels",
    220: "Vacation Homes",
    221: "Lodges",
    222: "Homestays",
    223: "Country Houses",
    224: "Luxury tents",
    225: "Capsule Hotels",
    228: "Chalets",
}
# The shared normalizer matches substrings, so "Resort Villages" would come out as a villa.
_TYPE_OVERRIDES: dict[int, PropertyType] = {212: "resort"}

_DETAIL_LANGUAGE = "en-us"  # captions and facility names are classified in English
_GRAPHQL_URL = r"/dml/graphql"
_STATE_SELECTOR = 'script[data-capla-store-data="apollo"]'
_STATE_TIMEOUT_MS = 30_000
_CARD_SELECTOR = '[data-testid="property-card"]'
# Buttons in the blocks that follow the result list: only "load more" lives there.
_LOAD_MORE_SELECTOR = f'div[role="list"]:has(> {_CARD_SELECTOR}) ~ div button[type="button"]'
_DIALOG_SELECTOR = 'div[role="dialog"][aria-modal="true"]'
_COOKIE_DECLINE_SELECTOR = "#onetrust-reject-all-handler"
_HOST_BLOCK_MARKER = 'data-testid="host-profile"'
_MORE_ATTEMPTS = 3
_MORE_TIMEOUT_S = 12.0

_STATE_SCRIPT = re.compile(
    r'<script\b[^>]*\bdata-capla-store-data="apollo"[^>]*>(.*?)</script>', re.DOTALL
)
_JSON_LD_SCRIPT = re.compile(
    r'<script\b[^>]*\btype="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL
)
_DESCRIPTION_BLOCK = re.compile(
    r'<p\b[^>]*\bdata-testid="property-description"[^>]*>.*?</p>', re.DOTALL
)
_PHOTO_SIZE_SEGMENT = re.compile(r"(/xdata/images/hotel/)[^/]+/")
_CAPTION_TAIL = re.compile(r"[\s,]+(?:at|in|of|near|from|by)?\s*$", re.IGNORECASE)


# ---------------------------------------------------------------- small pure helpers


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def property_type_for(type_id: object) -> PropertyType | None:
    """Our property type for a Booking accommodation type id. A known Booking type without
    a counterpart (boats, campgrounds) is "other"; an id never seen is None."""
    if isinstance(type_id, bool) or not isinstance(type_id, int):
        return None
    if type_id in _TYPE_OVERRIDES:
        return _TYPE_OVERRIDES[type_id]
    label = ACCOMMODATION_TYPES.get(type_id)
    if label is None:
        return None
    return normalize_property_type(label) or "other"


def type_filter_ids(property_types: Iterable[PropertyType]) -> list[int]:
    """Booking accommodation type ids covering the requested property types."""
    wanted = set(property_types)
    return sorted(tid for tid in ACCOMMODATION_TYPES if property_type_for(tid) in wanted)


def booking_language(language: str) -> str:
    """Booking's ``lang`` value for a query language ("en" is offered as en-us and en-gb)."""
    code = language.strip().lower().replace("_", "-")
    return "en-us" if code in ("", "en") else code


def build_search_url(query: SearchQuery, today: date) -> str:
    checkin = query.checkin or today + timedelta(days=DEFAULT_LEAD_DAYS)
    params: dict[str, str | int] = {
        "ss": query.location,
        "checkin": checkin.isoformat(),
        "checkout": (checkin + timedelta(days=query.nights)).isoformat(),
        "group_adults": query.adults,
        "no_rooms": 1,
        "group_children": 0,
        "selected_currency": query.currency.upper(),
        "lang": booking_language(query.language),
    }
    type_ids = type_filter_ids(query.property_types)
    if type_ids:
        params["nflt"] = ";".join(f"ht_id={tid}" for tid in type_ids)
    return f"{BASE_URL}/searchresults.html?{urlencode(params)}"


def property_url(country: str, page_name: str) -> str:
    """Canonical property URL: no dates, no language, no tracking parameters."""
    return f"{BASE_URL}/hotel/{country.lower()}/{page_name}.html"


def largest_photo_url(url: str) -> str:
    """The same signed image at the largest size the site itself links to."""
    return _PHOTO_SIZE_SEGMENT.sub(rf"\g<1>{LARGEST_PHOTO_SIZE}/", urljoin(IMAGE_HOST, url), 1)


def clean_caption(alt_text: str | None, property_name: str) -> str | None:
    """Booking's alt text without its "... at <property> in <city>" tail."""
    caption = _text(alt_text)
    if caption is None:
        return None
    index = caption.lower().find(property_name.strip().lower()) if property_name.strip() else -1
    if index >= 0:
        caption = _CAPTION_TAIL.sub("", caption[:index])
    return caption or None


def matches_query(listing: Listing, query: SearchQuery, *, check_type: bool) -> bool:
    """False when the listing is not what the query asks for. ``check_type`` is for results
    the site did not filter by property type itself."""
    if check_type and query.property_types and listing.property_type not in query.property_types:
        return False
    if query.min_price is not None and (
        listing.price_per_night is None or listing.price_per_night < query.min_price
    ):
        return False
    return query.min_stars is None or (
        listing.star_rating is not None and listing.star_rating >= query.min_stars
    )


# ---------------------------------------------------------------- embedded state


def extract_apollo_state(html: str) -> dict[str, Any]:
    """The Apollo cache embedded in a Booking page."""
    match = _STATE_SCRIPT.search(html)
    if match is None:
        raise SourceError(
            'Booking page has no embedded Apollo state (<script data-capla-store-data="apollo">)'
        )
    try:
        state = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise SourceError(f"Booking's embedded Apollo state is not valid JSON: {exc}") from exc
    if not isinstance(state, dict):
        raise SourceError("Booking's embedded Apollo state is not a JSON object")
    return state


def extract_search_payload(html: str) -> dict[str, Any]:
    """The search result object of a search results page (``results``, ``pagination``...)."""
    state = extract_apollo_state(html)
    queries = _mapping(_mapping(state.get("ROOT_QUERY")).get("searchQueries"))
    for key, value in queries.items():
        if key.startswith("search(") and isinstance(value, dict):
            return value
    raise SourceError("Booking's Apollo state has no ROOT_QUERY.searchQueries.search(...) entry")


def search_payload_from_graphql(data: object) -> dict[str, Any] | None:
    """The search result object of a ``FullSearch`` GraphQL response; None for the other
    operations that share the endpoint."""
    search = _mapping(_mapping(_mapping(data).get("data")).get("searchQueries")).get("search")
    if isinstance(search, dict) and isinstance(search.get("results"), list):
        return search
    return None


def search_total(payload: Mapping[str, Any]) -> int | None:
    """How many properties the whole search has, as reported with each batch."""
    total = _mapping(payload.get("pagination")).get("nbResultsTotal")
    return total if isinstance(total, int) and not isinstance(total, bool) else None


def applied_type_ids(payload: Mapping[str, Any]) -> set[int]:
    """Accommodation type ids the site says it filtered this search by."""
    options = payload.get("appliedFilterOptions")
    ids: set[int] = set()
    for option in options if isinstance(options, list) else []:
        match = re.fullmatch(r"ht_id=(\d+)", str(_mapping(option).get("urlId")))
        if match:
            ids.add(int(match.group(1)))
    return ids


@dataclass
class SearchCollector:
    """Listings gathered over the batches of one search, and whether to ask for more."""

    query: SearchQuery
    listings: dict[str, Listing] = field(default_factory=dict)
    received: int = 0
    total: int | None = None
    exhausted: bool = False
    _check_type: bool | None = field(default=None, init=False, repr=False)

    def add(self, payload: Mapping[str, Any]) -> None:
        """Take one batch (embedded state first, then GraphQL responses in order)."""
        batch = parse_search_payload(payload, nights=self.query.nights)
        if self._check_type is None:
            self._check_type = not applied_type_ids(payload)
        self.received += len(batch)
        self.total = search_total(payload)
        for listing in batch:
            if len(self.listings) < self.query.limit and matches_query(
                listing, self.query, check_type=self._check_type
            ):
                self.listings.setdefault(listing.source_id, listing)
        self.exhausted = not batch or (self.total is not None and self.received >= self.total)

    @property
    def wants_more(self) -> bool:
        return len(self.listings) < self.query.limit and not self.exhausted


# ---------------------------------------------------------------- search results


def parse_search_payload(payload: Mapping[str, Any], *, nights: int) -> list[Listing]:
    """Listings of one batch of search results (embedded state or GraphQL response)."""
    results = payload.get("results")
    if not isinstance(results, list):
        raise SourceError("Booking search payload has no 'results' list")
    rows = [row for row in results if isinstance(_mapping(row).get("basicPropertyData"), Mapping)]
    if results and not rows:
        raise SourceError("Booking search results carry no 'basicPropertyData' objects")
    return [_listing_from_result(row, nights) for row in rows]


def _listing_from_result(result: Mapping[str, Any], nights: int) -> Listing:
    basic = _mapping(result.get("basicPropertyData"))
    location = _mapping(basic.get("location"))
    hotel_id = basic.get("id")
    page_name = _text(basic.get("pageName"))
    country = _text(location.get("countryCode"))
    name = _text(_mapping(result.get("displayName")).get("text"))
    if hotel_id is None or page_name is None or country is None or name is None:
        missing = [
            label
            for label, value in (
                ("basicPropertyData.id", hotel_id),
                ("basicPropertyData.pageName", page_name),
                ("basicPropertyData.location.countryCode", country),
                ("displayName.text", name),
            )
            if value is None
        ]
        raise SourceError(f"Booking search result lacks {', '.join(missing)}")

    score, review_count = _review_summary(basic)
    price = _stay_price(result)
    photo_url = _main_photo_url(basic)
    return Listing(
        source="booking",
        source_id=str(hotel_id),
        url=property_url(country, page_name),
        name=name,
        property_type=property_type_for(basic.get("accommodationTypeId")),
        address=_text(location.get("address")),
        city=_text(location.get("city")),
        country_code=country_code(country),
        lat=_number(location.get("latitude")),
        lng=_number(location.get("longitude")),
        star_rating=_star_rating(basic.get("starRating")),
        review_score=score,
        review_count=review_count,
        price_per_night=round(price[0] / nights, 2) if price else None,
        currency=price[1] if price else None,
        photos=[Photo(url=photo_url)] if photo_url else [],
    )


def _review_summary(basic: Mapping[str, Any]) -> tuple[float | None, int | None]:
    """(score, count) of the guest reviews; (None, None) while there are none. Booking sends
    0.0 / 0 for a property without reviews."""
    reviews = _mapping(basic.get("reviewScore") or basic.get("reviews"))
    score = _number(reviews.get("score", reviews.get("totalScore")))
    count = _number(reviews.get("reviewCount", reviews.get("reviewsCount")))
    if not score or not count or not 0 < score <= 10:
        return None, None
    return score, int(count)


def _star_rating(star: object) -> float | None:
    value = _number(_mapping(star).get("value"))
    return value if value is not None and 0 < value <= 5 else None


def _stay_price(result: Mapping[str, Any]) -> tuple[float, str] | None:
    """(total price of the stay, currency) as displayed, or None when nothing is bookable."""
    display = _mapping(_mapping(result.get("priceDisplayInfoIrene")).get("displayPrice"))
    shown = _mapping(display.get("amountPerStay"))
    candidates: list[tuple[object, object]] = [
        (shown.get("amountUnformatted"), shown.get("currency"))
    ]
    blocks = result.get("blocks")
    if isinstance(blocks, list) and blocks:
        final = _mapping(_mapping(blocks[0]).get("finalPrice"))
        candidates.append((final.get("amount"), final.get("currency")))
    for raw_amount, raw_currency in candidates:
        amount, currency = _number(raw_amount), _text(raw_currency)
        if amount and amount > 0 and currency:
            return amount, currency.upper()
    return None


def _main_photo_url(basic: Mapping[str, Any]) -> str | None:
    main = _mapping(_mapping(basic.get("photos")).get("main"))
    for key in ("highResJpegUrl", "highResUrl", "lowResJpegUrl", "lowResUrl"):
        relative = _text(_mapping(main.get(key)).get("relativeUrl"))
        if relative:
            return largest_photo_url(relative)
    return None


# ---------------------------------------------------------------- property page


def parse_property_page(html: str, listing: Listing) -> Listing:
    """``listing`` completed from its property page. Fields the page does not carry keep
    the values the search gave them."""
    state = extract_apollo_state(html)
    prop = _first_entity(state, "Property:")
    if prop is None:
        raise SourceError("Booking property page state has no 'Property:' entity")
    if str(prop.get("id")) != listing.source_id:
        raise SourceError(
            f"Booking property page is for hotel {prop.get('id')}, expected {listing.source_id}"
        )
    basic = _first_entity(state, "BasicPropertyData:") or {}
    location = _mapping(basic.get("location"))
    json_ld = extract_json_ld(html)
    postal = _mapping(json_ld.get("address"))
    rating = _mapping(json_ld.get("aggregateRating"))

    name = _text(prop.get("name")) or _text(json_ld.get("name")) or listing.name
    address = _text(location.get("formattedAddress")) or _text(postal.get("streetAddress"))
    country = (
        country_code(_text(location.get("countryCode")))
        or country_code(_text(postal.get("addressCountry")))
        or country_code_from_address(address)
    )
    score = _number(rating.get("ratingValue"))
    best = _number(rating.get("bestRating")) or 10.0
    review_count = _number(rating.get("reviewCount"))
    if review_count is None:
        review_count = _number(_mapping(prop.get("reviews")).get("reviewsCount"))
    type_id = _mapping(_deref(state, prop.get("accommodationType"))).get("id")
    photos = _gallery_photos(state, prop, name)

    updates: dict[str, Any] = {
        "name": name,
        "property_type": property_type_for(type_id or basic.get("accommodationTypeId")),
        "address": address,
        "city": _text(location.get("city")),
        "region": _text(postal.get("addressRegion")),
        "country_code": country,
        "lat": _number(location.get("latitude")),
        "lng": _number(location.get("longitude")),
        "star_rating": _star_rating(state.get("StarRating:{}")),
        "review_score": round(score * 10 / best, 1) if score and 0 < score <= best else None,
        "review_count": int(review_count) if review_count else None,
        "description": property_description(html) or _text(json_ld.get("description")),
        "host_name": _host_name(html, state),
    }
    found = {field: value for field, value in updates.items() if value is not None}
    if photos:
        found["photos"] = photos
    amenities = _facilities(state)
    if amenities:
        found["amenities"] = amenities
    return listing.model_copy(update={**found, "detail_fetched": True, "scraped_at": utcnow()})


def extract_json_ld(html: str) -> dict[str, Any]:
    """The schema.org object describing the property; {} when the page has none."""
    for match in _JSON_LD_SCRIPT.finditer(html):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "@type" in data and "name" in data:
            return data
    return {}


def property_description(html: str) -> str | None:
    """The "About this property" text, paragraphs separated by blank lines."""
    match = _DESCRIPTION_BLOCK.search(html)
    if match is None:
        return None
    text = BeautifulSoup(match.group(0), "html.parser").get_text()
    paragraphs = [re.sub(r"\s+", " ", part).strip() for part in re.split(r"\n\s*\n", text)]
    return "\n\n".join(part for part in paragraphs if part) or None


def _first_entity(state: Mapping[str, Any], prefix: str) -> Mapping[str, Any] | None:
    for key, value in state.items():
        if key.startswith(prefix) and isinstance(value, Mapping):
            return value
    return None


def _deref(state: Mapping[str, Any], value: object) -> object:
    """Follow an Apollo ``{"__ref": key}`` pointer; other values pass through."""
    ref = _mapping(value).get("__ref")
    return state.get(ref) if isinstance(ref, str) else value


def _gallery_photos(
    state: Mapping[str, Any], prop: Mapping[str, Any], property_name: str
) -> list[Photo]:
    """Main gallery in the site's order, then room photos that are not part of it."""
    gallery: Mapping[str, Any] = {}
    for key, value in prop.items():
        if key.startswith("propertyGallery") and isinstance(value, Mapping):
            gallery = value
            break
    pointers: list[object] = [gallery.get("mainPhoto")]
    main = gallery.get("mainGalleryPhotos")
    if isinstance(main, list):
        pointers.extend(main)
    rooms = gallery.get("roomPhotos")
    if isinstance(rooms, list):
        for room in rooms:
            room_photos = _mapping(room).get("photos")
            if isinstance(room_photos, list):
                pointers.extend(room_photos)

    photos: list[Photo] = []
    seen: set[str] = set()
    for pointer in pointers:
        photo = _photo_from_entity(_mapping(_deref(state, pointer)), property_name)
        if photo is not None and photo.url not in seen:
            seen.add(photo.url)
            photos.append(photo)
    return photos


def _photo_from_entity(entity: Mapping[str, Any], property_name: str) -> Photo | None:
    url: str | None = None
    for key, value in entity.items():
        if key.startswith("resource("):
            resource = _mapping(value)
            url = _text(resource.get("absoluteUrl")) or _text(resource.get("relativeUrl"))
            if url:
                break
    if url is None:
        return None
    caption = clean_caption(_text(entity.get("altText")), property_name)
    width, height = _fitted_size(_mapping(entity.get("originalDimension")))
    return Photo(
        url=largest_photo_url(url),
        caption=caption,
        room=classify_room(caption),
        width=width,
        height=height,
    )


def _fitted_size(dimension: Mapping[str, Any]) -> tuple[int | None, int | None]:
    """Pixel size of the original scaled into the ``LARGEST_PHOTO_SIZE`` box, as the CDN
    does it (aspect kept, never enlarged)."""
    width, height = _number(dimension.get("width")), _number(dimension.get("height"))
    if not width or not height or width <= 0 or height <= 0:
        return None, None
    scale = min(_PHOTO_BOX[0] / width, _PHOTO_BOX[1] / height, 1.0)
    return round(width * scale), round(height * scale)


def _facilities(state: Mapping[str, Any]) -> list[str]:
    titles: list[str] = []
    for key, value in state.items():
        if not key.startswith("BaseFacility:"):
            continue
        instances = _mapping(value).get("instances")
        for instance in instances if isinstance(instances, list) else []:
            title = _text(_mapping(_deref(state, instance)).get("title"))
            if title and title not in titles:
                titles.append(title)
    return titles


def _host_name(html: str, state: Mapping[str, Any]) -> str | None:
    """The host's name when the page shows its host block ("Hosted by ..."). The state names
    a host on pages that show none; those stay None."""
    if _HOST_BLOCK_MARKER not in html:
        return None
    return _text(_mapping(_first_entity(state, "HotelierInfo:")).get("name"))


# ---------------------------------------------------------------- driving the browser


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "search"


def _read_state_page(ctx: SourceContext, page: Page, url: str) -> str:
    """HTML of the loaded page once its embedded state is there. A fresh browser first gets
    a script-only shell that reloads itself, so the state can arrive a few seconds late."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    try:
        page.wait_for_selector(_STATE_SELECTOR, state="attached", timeout=_STATE_TIMEOUT_MS)
    except PlaywrightTimeoutError as exc:
        reason = ctx.browser.block_reason(page)
        if reason is not None:
            raise BlockedError(f"{reason}: {url}", url=url) from exc
        raise SourceError(
            f"Booking page never delivered its embedded Apollo state ({_STATE_SELECTOR}): {url}"
        ) from exc
    return page.content()


def _dismiss_overlays(page: Page) -> None:
    """Close the cookie banner (decline) and the sign-in pop-up with their own buttons. The
    pop-up is modal: while it is open the result list does not load further batches."""
    decline = page.locator(_COOKIE_DECLINE_SELECTOR)
    if decline.count() and decline.first.is_visible():
        decline.first.click()
        page.wait_for_timeout(500)
    dialog = page.locator(_DIALOG_SELECTOR)
    if dialog.count() and dialog.first.is_visible():
        close = dialog.first.locator("button").first
        # The close button is the icon-only first button; anything with a caption is an offer.
        if close.count() and not close.inner_text().strip():
            close.click()
            page.wait_for_timeout(500)


def _new_batch(capture: Capture, consumed: int) -> tuple[dict[str, Any], int] | None:
    """The first unread search batch among the captured GraphQL responses, with the number
    of responses read so far."""
    for index in range(consumed, len(capture.items)):
        payload = search_payload_from_graphql(capture.items[index].data)
        if payload is not None:
            return payload, index + 1
    return None


def _request_more(
    ctx: SourceContext, page: Page, capture: Capture, consumed: int
) -> tuple[dict[str, Any], int] | None:
    """Make the page load its next batch the way a visitor does: scroll to the end of the
    list, press "load more" when the page shows that button. None when nothing arrives."""
    for _ in range(_MORE_ATTEMPTS):
        _dismiss_overlays(page)
        page.locator(_CARD_SELECTOR).last.scroll_into_view_if_needed()
        ctx.browser.scroll(page, steps=2, pixels=1500)
        button = page.locator(_LOAD_MORE_SELECTOR)
        if button.count() and button.first.is_visible():
            button.first.click()
        waited = 0.0
        while waited < _MORE_TIMEOUT_S:
            batch = _new_batch(capture, consumed)
            if batch is not None:
                return batch
            page.wait_for_timeout(250)
            waited += 0.25
        # Leave the end of the list so that the next attempt scrolls into it again.
        page.mouse.wheel(0, -2500)
        ctx.browser.pause(page)
    return None


class BookingSource(Source):
    name = "booking"

    def search(self, query: SearchQuery, ctx: SourceContext) -> list[Listing]:
        url = build_search_url(query, date.today())
        label = f"search-{_slug(query.location)}"
        collector = SearchCollector(query)
        page = ctx.browser.new_page()
        try:
            with ctx.browser.capture_json(page, _GRAPHQL_URL) as capture:
                ctx.browser.goto(page, url)
                html = _read_state_page(ctx, page, url)
                ctx.save_raw(f"{label}-1.html", html)
                collector.add(extract_search_payload(html))
                ctx.browser.pause(page, 1.5, 2.5)  # the sign-in pop-up opens after a moment
                consumed, batch_no = 0, 1
                while collector.wants_more:
                    more = _request_more(ctx, page, capture, consumed)
                    if more is None and collector.total is None:
                        break
                    if more is None:
                        raise SourceError(
                            f"Booking search stopped after {collector.received} of "
                            f"{collector.total} results: the page requested no further batch "
                            f"({url})"
                        )
                    payload, consumed = more
                    batch_no += 1
                    ctx.save_raw(f"{label}-{batch_no}.json", payload)
                    collector.add(payload)
        finally:
            page.close()
        log.info("booking: %d listings for %r", len(collector.listings), query.location)
        return list(collector.listings.values())

    def detail(self, listing: Listing, ctx: SourceContext) -> Listing:
        url = f"{listing.url}?{urlencode({'lang': _DETAIL_LANGUAGE})}"
        page = ctx.browser.new_page()
        try:
            ctx.browser.goto(page, url)
            html = _read_state_page(ctx, page, url)
        finally:
            page.close()
        ctx.save_raw(f"property-{listing.source_id}.html", html)
        return parse_property_page(html, listing)
