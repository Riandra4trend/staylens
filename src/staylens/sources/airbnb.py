"""Airbnb stays: search results and listing pages, read from the JSON the site embeds.

Both page kinds are server-rendered with a ``<script id="data-deferred-state-0">`` holding the
GraphQL responses the page was built from (``niobeClientData``: ``StaysSearch`` for a result
page, ``StaysPdpSections`` for a listing). That script is the primary source because it is
there as soon as the document is parsed; the same operations requested over ``/api/v3/`` while
the page loads are collected as a fallback and have the identical shape. Nothing is read from
rendered markup.

Search decisions
- Paging follows the site's own cursors (``paginationInfo.pageCursors``): each further page is
  the same URL with ``cursor=<the entry after the one just requested>``, 18 results a page. The
  site listed 5 to 14 pages in the captures; a search loads at most 15.
- Property types use the site's "Property type" filter (``l2_property_type_ids[]``: House 1,
  Guesthouse 2, Apartment 3, Hotel 4). Airbnb has no villa filter: villas sit in "House", so
  villa and house both send House, plus "Entire home" (``room_types[]``) when only villas,
  houses or apartments are wanted. The House category also returns studios and rooms that
  hosts filed under "Home", so the wanted types are enforced again on each parsed listing.
- The wanted types are ``query.property_types``; without them, the type words found in
  ``query.keywords`` ("luxury villa" -> villa). Other keywords have no counterpart on Airbnb
  and are not sent, and ``min_stars`` is ignored (Airbnb has no star classification).
- A listing's type comes from the card label ("Villa in Dubai"). "Home in ..." is Airbnb's
  catch-all label for the House category, so a home whose own name says villa counts as one.
- ``price_per_night`` is the price shown on the card for the requested stay (the discounted
  one when there is a discount) divided by the number of nights named next to it ("for 2
  nights"). A price whose qualifier names no night count is left out rather than guessed.
- ``min_price`` maps to ``price_min``, which the site applies to the trip total ("Trip price,
  includes all fees"), so it is sent as ``min_price * nights`` and enforced again on the
  parsed nightly price.
- Search cards carry no region or country; ``detail`` fills them.

Photos are served by Airbnb's image CDN, which accepts a fixed set of ``im_w`` widths and
scales up when asked for more than the original. Listing pages state each original width, so
the largest variant the original can fill is requested (up to 10% upscaling is accepted, as
the next smaller step would throw a quarter of the pixels away): a small original stays
small and is not mistaken for a usable photo downstream. Search cards do not state it, so
they use the 1440 px variant. ``Photo.width`` is the variant's width (the CDN serves exactly
it); ``Photo.height`` follows from the aspect ratio and can be one pixel off the served file.
Hosts who never arranged a photo tour have no room names, and their captions are often the
camera's file names: those are dropped, and such photos carry no room.
"""

from __future__ import annotations

import base64
import html
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, ClassVar, get_args
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from staylens.errors import SourceError
from staylens.schemas.common import utcnow
from staylens.schemas.leads import Listing, Photo, PropertyType, SearchQuery, SourceName
from staylens.sources.base import Source, SourceContext
from staylens.sources.common import classify_room, country_code, normalize_property_type

log = logging.getLogger(__name__)

BASE_URL = "https://www.airbnb.com"
SEARCH_OPERATION = "StaysSearch"
DETAIL_OPERATION = "StaysPdpSections"

_SEARCH_CONTAINER = ("data", "presentation", "staysSearch", "results")
_DETAIL_CONTAINER = ("data", "node", "pdpPresentation")

_MAX_PAGES = 15
_PAYLOAD_WAIT_S = 15.0
_IMAGE_WIDTHS = (720, 1200, 1440, 1920, 2560)
_SEARCH_IMAGE_WIDTH = 1440

_L2_TYPE_IDS: dict[PropertyType, int] = {
    "villa": 1,
    "house": 1,
    "guesthouse": 2,
    "apartment": 3,
    "hotel": 4,
    "resort": 4,
    "hostel": 4,
}
_ENTIRE_HOME_TYPES: frozenset[PropertyType] = frozenset({"villa", "house", "apartment"})
_TYPE_WORDS: dict[str, PropertyType] = {
    word: kind for kind in get_args(PropertyType) if kind != "other" for word in (kind, f"{kind}s")
}
_FILE_NAME_CAPTION = re.compile(r"[A-Za-z]{1,4}[_-]?\d{3,}\S*")

_STATE_SCRIPT = re.compile(
    r'<script\b[^>]*\bid="data-deferred-state[^"]*"[^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE
)
_RATING = re.compile(r"(\d+(?:[.,]\d+)?)\s*\(([\d.,\s]+)\)")


@dataclass(frozen=True)
class SearchPage:
    listings: list[Listing]
    next_cursor: str | None


# ---------------------------------------------------------------- small readers


def _dig(value: Any, *keys: str) -> Any:
    """``value[k1][k2]...`` through nested dicts; None as soon as a level is missing."""
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return re.sub(r"\s+", " ", value).strip() or None


def _ugc_text(value: Any) -> str | None:
    """Host-written text, in the translation the site chose for the visitor."""
    return _text(_dig(value, "localizedStringWithTranslationPreference")) or _text(
        _dig(value, "localizedString")
    )


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _coordinates(lat: Any, lng: Any) -> tuple[float, float] | None:
    latitude, longitude = _number(lat), _number(lng)
    if latitude is None or longitude is None:
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return latitude, longitude


def decode_listing_id(node_id: Any) -> str | None:
    """Numeric listing id from a GraphQL node id (base64 of ``DemandStayListing:35561050``).
    Ids that are already numeric pass through."""
    if isinstance(node_id, int) and not isinstance(node_id, bool):
        return str(node_id)
    if not isinstance(node_id, str) or not node_id:
        return None
    if node_id.isdigit():
        return node_id
    try:
        decoded = base64.b64decode(node_id, validate=True).decode("ascii")
    except ValueError:
        return None
    tail = decoded.rpartition(":")[2]
    return tail if tail.isdigit() else None


def listing_url(listing_id: str) -> str:
    return f"{BASE_URL}/rooms/{listing_id}"


# Any of Airbnb's country sites: airbnb.com, www.airbnb.co.id, fr.airbnb.ca, airbnb.com.au.
_SITE_HOST = re.compile(r"^(?:[a-z0-9-]+\.)?airbnb(?:\.[a-z]{2,3}){1,2}$")
_ROOM_PATH = re.compile(r"^/rooms/(?:plus/)?(\d+)(?:/|$)")


def listing_id_in_url(url: str) -> str | None:
    """The listing id in a room page address on any Airbnb country site, whatever query it
    carries (``https://www.airbnb.co.id/rooms/48024346?source_impression_id=...``)."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not _SITE_HOST.fullmatch(
        (parts.hostname or "").lower()
    ):
        return None
    match = _ROOM_PATH.match(parts.path)
    return match.group(1) if match else None


def parse_money(text: Any) -> float | None:
    """Amount in a displayed price, whichever separator convention the locale uses
    (``$3,628``, ``$1,813.75``, ``1.813,75 €``). A last group of exactly three digits is a
    thousands group."""
    if not isinstance(text, str):
        return None
    digits = re.sub(r"[^\d.,]", "", text).strip(".,")
    if not digits:
        return None
    last = max(digits.rfind("."), digits.rfind(","))
    fraction = digits[last + 1 :] if last != -1 else ""
    if last == -1 or len(fraction) == 3:
        whole, fraction = digits, ""
    else:
        whole = digits[:last]
    whole = re.sub(r"[.,]", "", whole)
    if not whole:
        return None
    return float(f"{whole}.{fraction}" if fraction else whole)


def nightly_price(display_price: Any) -> float | None:
    """Per-night price from a card's ``structuredDisplayPrice``: the stay price shown (the
    discounted one when there is a discount) divided by the nights its qualifier names."""
    line = _dig(display_price, "primaryLine")
    total = parse_money(_dig(line, "discountedPrice")) or parse_money(_dig(line, "price"))
    qualifier = _dig(line, "qualifier")
    if total is None or not isinstance(qualifier, str):
        return None
    nights = re.search(r"\d+", qualifier)
    if nights is None or int(nights.group()) == 0:
        return None
    return round(total / int(nights.group()), 2)


def parse_rating(label: Any) -> tuple[float | None, int | None]:
    """``"4.83 (12)"`` -> (9.66, 12): Airbnb's 0-5 average doubled to our 0-10 scale, and the
    review count. Listings without reviews say "New" or nothing: (None, None)."""
    match = _RATING.search(label) if isinstance(label, str) else None
    if match is None:
        return None, None
    rating = float(match.group(1).replace(",", "."))
    count = re.sub(r"\D", "", match.group(2))
    score = round(rating * 2, 2) if 0 <= rating <= 5 else None
    return score, int(count) if count else None


def property_type_for(label: str | None, name: str | None) -> PropertyType | None:
    """Our type for Airbnb's type label, letting the listing's own name decide where the label
    cannot: no usable label, or the catch-all "Home" on a listing that calls itself a villa."""
    kind = normalize_property_type(label)
    if kind is None:
        return normalize_property_type(name)
    if kind == "house" and normalize_property_type(name) == "villa":
        return "villa"
    return kind


def photo_variant(
    url: str, original_width: int | None, default_width: int
) -> tuple[str, int | None]:
    """URL and pixel width of the size variant to download: the largest CDN width the
    original fills to within 10%, the smallest one for tiny originals, ``default_width`` when
    the original size is unknown. Only Airbnb's own image CDN takes ``im_w``; any other URL
    is returned untouched, its width unknown."""
    parts = urlsplit(url)
    if not (parts.hostname or "").endswith("muscache.com") or not parts.path.startswith("/im/"):
        return url, None
    if original_width is None or original_width <= 0:
        width = default_width
    else:
        fitting = [w for w in _IMAGE_WIDTHS if w * 10 <= original_width * 11]
        width = fitting[-1] if fitting else _IMAGE_WIDTHS[0]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, f"im_w={width}", "")), width


def _photo(
    url: str,
    *,
    original_width: int | None,
    aspect_ratio: float | None,
    default_width: int,
    caption: str | None,
    room_label: str | None,
) -> Photo:
    if caption and _FILE_NAME_CAPTION.fullmatch(caption):
        caption = None  # "IMG_2041", "NAS00335-HDR": what the camera called the file
    sized_url, width = photo_variant(url, original_width, default_width)
    return Photo(
        url=sized_url,
        caption=caption or room_label,
        room=classify_room(room_label) or classify_room(caption),
        width=width,
        height=round(width / aspect_ratio) if width and aspect_ratio else None,
    )


def html_to_text(markup: str) -> str:
    """Listing descriptions arrive as light HTML (``<br />``, ``<b>``): keep the line breaks,
    drop the tags."""
    text = re.sub(r"<br\s*/?>", "\n", markup, flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# ---------------------------------------------------------------- embedded state


def embedded_payload(page_html: str, operation: str) -> dict[str, Any]:
    """The GraphQL response for ``operation`` that the page embeds in its deferred-state
    script (``niobeClientData`` is a list of ``[cache key, response]`` pairs, the key starting
    with the operation name). Raises SourceError naming the part that is missing."""
    scripts = _STATE_SCRIPT.findall(page_html)
    if not scripts:
        raise SourceError('Airbnb page has no <script id="data-deferred-state-…"> element')
    entries: list[Any] = []
    for script in scripts:
        try:
            state = json.loads(script)
        except json.JSONDecodeError as exc:
            raise SourceError(f"Airbnb deferred-state script is not valid JSON: {exc}") from exc
        client_data = _dig(state, "niobeClientData")
        if isinstance(client_data, list):
            entries.extend(client_data)
    if not entries:
        raise SourceError("Airbnb deferred state has no niobeClientData entries")
    for entry in entries:
        if (
            isinstance(entry, list)
            and len(entry) == 2
            and isinstance(entry[0], str)
            and entry[0].startswith(f"{operation}:")
            and isinstance(entry[1], dict)
        ):
            payload: dict[str, Any] = entry[1]
            return payload
    raise SourceError(f"Airbnb deferred state has no {operation} entry in niobeClientData")


# ---------------------------------------------------------------- search


def wanted_types(query: SearchQuery) -> list[PropertyType]:
    """Types the search is restricted to: ``property_types``, else the type words in
    ``keywords``; empty when the query names none."""
    if query.property_types:
        return list(dict.fromkeys(query.property_types))
    words = re.findall(r"[a-z]+", (query.keywords or "").lower())
    return list(dict.fromkeys(_TYPE_WORDS[word] for word in words if word in _TYPE_WORDS))


def _location_slug(location: str) -> str:
    parts = [re.sub(r"[\s/]+", "-", part.strip()) for part in location.split(",")]
    return quote("--".join(part for part in parts if part), safe="-")


def build_search_url(
    query: SearchQuery, *, today: date | None = None, cursor: str | None = None
) -> str:
    """Stays search URL for ``query``; ``cursor`` selects a later result page."""
    checkin = query.checkin or (today or date.today()) + timedelta(days=30)
    checkout = checkin + timedelta(days=query.nights)
    params: list[tuple[str, str]] = [
        ("query", query.location),
        ("checkin", checkin.isoformat()),
        ("checkout", checkout.isoformat()),
        ("adults", str(query.adults)),
        ("currency", query.currency.upper()),
        ("locale", query.language),
    ]
    types = wanted_types(query)
    # A type the site has no filter for (``other``) must not be filtered away by the others.
    if types and all(kind in _L2_TYPE_IDS for kind in types):
        if _ENTIRE_HOME_TYPES.issuperset(types):
            params.append(("room_types[]", "Entire home/apt"))
        for type_id in sorted({_L2_TYPE_IDS[kind] for kind in types}):
            params.append(("l2_property_type_ids[]", str(type_id)))
    if query.min_price:
        params += [
            ("price_filter_input_type", "2"),
            ("price_filter_num_nights", str(query.nights)),
            ("price_min", str(math.floor(query.min_price * query.nights))),
        ]
    if cursor:
        params.append(("cursor", cursor))
    return f"{BASE_URL}/s/{_location_slug(query.location)}/homes?{urlencode(params)}"


def _search_photos(card: dict[str, Any]) -> list[Photo]:
    photos: list[Photo] = []
    seen: set[str] = set()
    for picture in _dicts(card.get("contextualPictures")):
        url = picture.get("picture")
        if not isinstance(url, str) or not url.startswith("http") or url in seen:
            continue
        seen.add(url)
        photos.append(
            _photo(
                url,
                original_width=None,
                aspect_ratio=_number(_dig(picture, "picturePresentationMetadata", "aspectRatio")),
                default_width=_SEARCH_IMAGE_WIDTH,
                caption=_text(picture.get("caption")),
                room_label=None,
            )
        )
    return photos


def _search_listing(card: dict[str, Any], currency: str) -> Listing | None:
    stay = card.get("demandStayListing")
    listing_id = decode_listing_id(_dig(stay, "id"))
    if listing_id is None:
        return None  # cards that are not a single listing (inserts between results)
    label = _text(card.get("title"))
    name = (
        _ugc_text(card.get("nameLocalized"))
        or _ugc_text(_dig(stay, "description", "name"))
        or _text(card.get("subtitle"))
        or label
    )
    if name is None:
        log.warning("airbnb: search result %s has no name, skipped", listing_id)
        return None
    coordinate = _dig(stay, "location", "coordinate")
    position = _coordinates(_dig(coordinate, "latitude"), _dig(coordinate, "longitude"))
    score, count = parse_rating(card.get("avgRatingLocalized"))
    price = nightly_price(card.get("structuredDisplayPrice"))
    return Listing(
        source="airbnb",
        source_id=listing_id,
        url=listing_url(listing_id),
        name=name,
        property_type=property_type_for(label.partition(" in ")[0] if label else None, name),
        city=_text(card.get("eyebrowLocation")),
        lat=position[0] if position else None,
        lng=position[1] if position else None,
        review_score=score,
        review_count=count,
        price_per_night=price,
        currency=currency if price is not None else None,
        photos=_search_photos(card),
    )


def _next_cursor(results: dict[str, Any], cursor: str | None) -> str | None:
    cursors = [
        c for c in _dig(results, "paginationInfo", "pageCursors") or [] if isinstance(c, str)
    ]
    if not cursors:
        return None
    if cursor is None:
        index = 0
    elif cursor in cursors:
        index = cursors.index(cursor)
    else:
        return None
    return cursors[index + 1] if index + 1 < len(cursors) else None


def parse_search_page(payload: dict[str, Any], *, cursor: str | None, currency: str) -> SearchPage:
    """Listings of one ``StaysSearch`` response and the cursor of the page after it.
    ``cursor`` is the one this page was requested with (None for the first page); ``currency``
    is the one the search asked prices in."""
    results = _dig(payload, *_SEARCH_CONTAINER)
    if not isinstance(results, dict):
        raise SourceError(f"Airbnb search payload has no {'.'.join(_SEARCH_CONTAINER)}")
    cards = results.get("searchResults")
    if not isinstance(cards, list):
        raise SourceError(
            f"Airbnb search payload has no {'.'.join(_SEARCH_CONTAINER)}.searchResults list"
        )
    listings = [
        listing
        for card in _dicts(cards)
        if (listing := _search_listing(card, currency)) is not None
    ]
    return SearchPage(listings=listings, next_cursor=_next_cursor(results, cursor))


def matches_query(listing: Listing, query: SearchQuery) -> bool:
    """The filters the site does not apply exactly: wanted types and the nightly minimum
    price (a listing without a price cannot meet a minimum)."""
    types = wanted_types(query)
    if types and listing.property_type not in types:
        return False
    if query.min_price:
        return listing.price_per_night is not None and listing.price_per_night >= query.min_price
    return True


# ---------------------------------------------------------------- listing page


def _detail_photos(presentation: dict[str, Any]) -> list[Photo]:
    """The whole photo set in the host's display order (``heroMedia``), each photo labelled
    with the room the photo tour files it under. The tour's catch-all stop ("Additional
    photos") is not a room name, so those photos keep only their own caption."""
    rooms: dict[str, str] = {}
    images: list[dict[str, Any]] = []
    for edge in _dicts(_dig(presentation, "heroMedia", "edges")):
        image = _dig(edge, "node", "image")
        if isinstance(image, dict):
            images.append(image)
    for stop in _dicts(_dig(presentation, "mediaTour", "stops")):
        stop_id = stop.get("id")
        catch_all = isinstance(stop_id, str) and stop_id.endswith("-additional")
        stop_name = None if catch_all else _text(stop.get("name"))
        for item in _dicts(stop.get("items")):
            image = item.get("image")
            if not isinstance(image, dict):
                continue
            images.append(image)
            uri = image.get("uri")
            if stop_name and isinstance(uri, str):
                rooms.setdefault(uri, stop_name)
    photos: list[Photo] = []
    seen: set[str] = set()
    for image in images:
        uri = image.get("uri")
        if not isinstance(uri, str) or not uri.startswith("http") or uri in seen:
            continue
        seen.add(uri)
        meta = image.get("assetMetadata")
        width, height = _number(_dig(meta, "originalWidth")), _number(_dig(meta, "originalHeight"))
        aspect = width / height if width and height else _number(_dig(meta, "aspectRatio"))
        photos.append(
            _photo(
                uri,
                original_width=int(width) if width else None,
                aspect_ratio=aspect,
                default_width=_IMAGE_WIDTHS[-1],
                caption=_ugc_text(_dig(image, "caption", "user")),
                room_label=rooms.get(uri),
            )
        )
    return photos


def _amenities(presentation: dict[str, Any]) -> list[str]:
    titles: list[str] = []
    for group in _dicts(_dig(presentation, "amenities", "seeAllAmenitiesGroups")):
        for amenity in _dicts(group.get("amenities")):
            title = _text(amenity.get("title"))
            # The last group lists what the place does NOT have (available: false).
            if title and amenity.get("available") is not False:
                titles.append(title)
    return list(dict.fromkeys(titles))


def _place_parts(presentation: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """(city, region, country code). The location section is headed "City, Country" or
    "City, Region, Country": as its subtitle, or as the title of the neighbourhood text when
    the host wrote one. The breadcrumb trail (Airbnb > country > region > city) supplies what
    the heading leaves out, provided it names the same country."""
    location = presentation.get("location")
    details = [
        *_dicts(_dig(location, "seeAllLocationDetails")),
        *_dicts(_dig(location, "previewLocationDetails")),
    ]
    heading = _text(_dig(location, "subtitle")) or next(
        (_text(d.get("title")) for d in details if d.get("id") == "neighborhood"), None
    )
    parts = [part.strip() for part in (heading or "").split(",") if part.strip()]
    code = country_code(parts[-1]) if len(parts) >= 2 else None
    city = parts[0] if parts else None
    region = parts[1] if len(parts) >= 3 and code is not None else None
    crumbs = [
        _text(crumb.get("title"))
        for crumb in _dicts(_dig(presentation, "seoLinks", "breadcrumbs"))[1:]
    ]
    if len(crumbs) == 3 and all(crumbs):
        crumb_code = country_code(crumbs[0])
        if crumb_code is not None and code in (None, crumb_code):
            code, region, city = crumb_code, region or crumbs[1], city or crumbs[2]
    return city or _text(presentation.get("localizedLocation")), region, code


def parse_detail(payload: dict[str, Any], listing: Listing) -> Listing:
    """``listing`` completed from a ``StaysPdpSections`` response. Values the page does not
    carry keep what the search found; Airbnb publishes no email, phone or website."""
    node = _dig(payload, "data", "node")
    presentation = _dig(payload, *_DETAIL_CONTAINER)
    if not isinstance(presentation, dict):
        raise SourceError(
            f"Airbnb listing payload has no {'.'.join(_DETAIL_CONTAINER)} ({listing.url})"
        )
    name = _ugc_text(_dig(presentation, "title", "content")) or listing.name
    type_code = _text(_dig(node, "propertyType"))
    type_label = (type_code.replace("_", " ") if type_code else None) or _text(
        _dig(presentation, "sharingConfig", "propertyType")
    )
    position = _coordinates(
        _dig(presentation, "location", "latitude"), _dig(presentation, "location", "longitude")
    ) or _coordinates(
        _dig(node, "location", "coordinate", "latitude"),
        _dig(node, "location", "coordinate", "longitude"),
    )
    city, region, code = _place_parts(presentation)
    stats = _dig(presentation, "quality", "listingRatingStats", "overallRatingStats")
    rating, count_text = _number(_dig(stats, "ratingAverage")), _dig(stats, "ratingCount")
    count = re.sub(r"\D", "", str(count_text)) if isinstance(count_text, (str, int)) else ""
    description_html = _dig(presentation, "descriptions", "longDescriptionHtml")
    description = html_to_text(
        _dig(description_html, "localizedStringWithTranslationPreference")
        or _dig(description_html, "localizedString")
        or ""
    )
    photos = _detail_photos(presentation)
    return listing.model_copy(
        update={
            "name": name,
            "property_type": property_type_for(type_label, name) or listing.property_type,
            "city": city or listing.city,
            "region": region or listing.region,
            "country_code": code or listing.country_code,
            "lat": position[0] if position else listing.lat,
            "lng": position[1] if position else listing.lng,
            "review_score": (
                round(rating * 2, 2)
                if rating is not None and 0 < rating <= 5
                else listing.review_score
            ),
            "review_count": int(count) if count else listing.review_count,
            "description": description or listing.description,
            "amenities": _amenities(presentation) or listing.amenities,
            "photos": photos or listing.photos,
            "host_name": _text(_dig(presentation, "hostInfo", "passportData", "name"))
            or listing.host_name,
            "detail_fetched": True,
            "scraped_at": utcnow(),
        }
    )


# ---------------------------------------------------------------- driving the browser


def _load_payload(
    ctx: SourceContext, page: Any, url: str, operation: str, container: tuple[str, ...]
) -> dict[str, Any]:
    """Open ``url`` and return the ``operation`` response that carries ``container``: the
    embedded one, else one the page requested from the API while loading."""
    embedded_error: SourceError | None = None
    with ctx.browser.capture_json(page, rf"/api/v3/{operation}/") as capture:
        ctx.browser.goto(page, url)
        waited = 0.0
        while True:
            candidates: list[Any] = []
            try:
                candidates.append(embedded_payload(page.content(), operation))
            except SourceError as exc:
                embedded_error = exc
            candidates += [item.data for item in capture.items if item.status == 200]
            for candidate in candidates:
                if isinstance(candidate, dict) and _dig(candidate, *container) is not None:
                    payload: dict[str, Any] = candidate
                    return payload
            if waited >= _PAYLOAD_WAIT_S:
                break
            page.wait_for_timeout(500)
            waited += 0.5
    reason = f": {embedded_error}" if embedded_error is not None else ""
    raise SourceError(
        f"Airbnb {operation}: neither the embedded state nor an API response of {url} carried "
        f"{'.'.join(container)}{reason}"
    )


class AirbnbSource(Source):
    name: ClassVar[SourceName] = "airbnb"

    def search(self, query: SearchQuery, ctx: SourceContext) -> list[Listing]:
        today = date.today()
        currency = query.currency.upper()
        found: dict[str, Listing] = {}
        seen: set[str] = set()
        cursor: str | None = None
        page = ctx.browser.new_page()
        try:
            for number in range(1, _MAX_PAGES + 1):
                url = build_search_url(query, today=today, cursor=cursor)
                payload = _load_payload(ctx, page, url, SEARCH_OPERATION, _SEARCH_CONTAINER)
                ctx.save_raw(f"search_{query.location}_p{number}.json", payload)
                parsed = parse_search_page(payload, cursor=cursor, currency=currency)
                fresh = [item for item in parsed.listings if item.source_id not in seen]
                seen.update(item.source_id for item in fresh)
                found.update((item.source_id, item) for item in fresh if matches_query(item, query))
                # A page without a single unseen listing means the cursors loop: stop.
                if len(found) >= query.limit or not fresh or parsed.next_cursor is None:
                    break
                cursor = parsed.next_cursor
        finally:
            page.close()
        return list(found.values())[: query.limit]

    def detail(self, listing: Listing, ctx: SourceContext) -> Listing:
        page = ctx.browser.new_page()
        try:
            payload = _load_payload(ctx, page, listing.url, DETAIL_OPERATION, _DETAIL_CONTAINER)
        finally:
            page.close()
        ctx.save_raw(f"detail_{listing.source_id}.json", payload)
        return parse_detail(payload, listing)

    def listing_for_url(self, url: str) -> Listing | None:
        listing_id = listing_id_in_url(url)
        if listing_id is None:
            return None
        # The name stands in until the detail page gives the listing's title.
        return Listing(
            source="airbnb",
            source_id=listing_id,
            url=listing_url(listing_id),
            name=f"Airbnb listing {listing_id}",
        )
