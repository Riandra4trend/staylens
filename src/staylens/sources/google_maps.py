"""Google Maps places: businesses in an area with their own website and phone, and the lookup
of one named property.

What a visit yields, as measured on live result lists (signed out, ``hl=en``):

* The result cards carry the place link, the name, the rating and often a website link (24 of
  30 cards for villas on Palm Jumeirah, 25 of 30 on Mykonos), the phone only as bare text on
  some cards (14 and 28 of 30) and never the address parts or the country. Cards alone are
  not enough.
* The page's own search response (``/search?tbm=map``, 20 places each, requested again as the
  list is scrolled) carries every field of every listed place: website, phone, address,
  coordinates, rating, categories, country and one to four photos. Two listed places without
  a website there were opened: their panels had no website row either. So ``search`` reads
  the cards for *which* places are listed and in what order, takes the fields from the
  responses, and opens a place panel only for a card the responses did not cover - with a
  pause between panels. A whole result list normally costs one page load and no panel visits.
* A query that names one place lands on its panel instead of a list; the same response then
  holds that single place.

What the adapter relies on, most stable first:

* place links (``/maps/place/<name>/data=...!1s<feature id>...!3d<lat>!4d<lng>``);
* panel rows by ``data-item-id`` (``address``, ``authority`` = website, ``phone:tel:...``),
  ``role="feed"`` / ``role="article"`` / ``role="main"``, ``aria-label`` values and the gallery
  tiles' ``data-photo-index``. No obfuscated class name is used anywhere;
* the header photo button and the category button of a panel (found by what they contain and
  by ``jsaction*="category"``), which are less dependable than the rows above;
* in the responses, positions inside one place array (10 feature id, 11 name, 7 website,
  178 phone, 39 address, 183 address parts, 9 coordinates, 4 rating, 13 categories, 243
  country; photo lists at 37, 51, 72). They are positional and undocumented, hence the
  weakest link. The place arrays themselves are *found* by shape (feature id at 10, name at
  11), not by a fixed path: the path was different in each of the three response kinds seen
  (result list, single place, ``/maps/preview/place``).

``source_id`` is the hex feature id (``0x3e5f...:0xd290...``), not the CID: it is spelled out
in every place link and in every response, it alone is enough to open the place again
(``place_url``), and the CID is just its second half in decimal (``feature_id_to_cid``), while
a CID cannot be turned back into a feature id.

``website`` is the destination Google shows, with ``google.com/url`` redirects unwrapped and
tracking parameters dropped, and is otherwise unfiltered: for vacation rentals that Google
imported from booking channels it is a channel link (booking.com, vrbo.com, a metasearch
site), not the owner's site. Telling those apart is the enrichment step's job.

Photos are flat pictures only: video posters, Street View thumbnails and photospheres are left
out, and every URL is rewritten to one large size variant.

Labels are parsed by their numbers and structure, not their words, so that other ``hl``
languages can work; only ``hl=en`` was run live. Two things are English: the end-of-list
sentence (a list that stops growing ends the scroll in any language) and the category words
``normalize_property_type`` understands. Google's cookie-consent page (EU traffic) is answered
once with its first visible button, which is "Reject all". Bot walls surface as
``BlockedError`` from the browser session and are not worked around.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field, fields, replace
from types import TracebackType
from typing import Any, ClassVar, Literal
from urllib.parse import parse_qs, quote, quote_plus, unquote, unquote_plus, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag

from staylens.errors import BlockedError, SourceError
from staylens.schemas.leads import Listing, Photo, PropertyType, SearchQuery, SourceName
from staylens.sources.base import Source, SourceContext
from staylens.sources.common import (
    country_code,
    country_code_from_address,
    normalize_property_type,
)

log = logging.getLogger(__name__)

BASE_URL = "https://www.google.com"
DEFAULT_KEYWORDS = "luxury villa"
MATCH_THRESHOLD = 0.55
MAX_DETAIL_PHOTOS = 10

_LOOKUP_LANGUAGE = "en"
_PHOTO_LONG_EDGE = 2400
_SCROLL_PIXELS = 2200
_STALL_ROUNDS = 4
_RESULTS_TIMEOUT_MS = 25_000
_GALLERY_TIMEOUT_MS = 10_000
_CONSENT_TIMEOUT_MS = 30_000
_PAYLOAD_WAIT_S = 8.0
_END_OF_LIST = "reached the end of the list"

_FEED = 'div[role="feed"]'
# The list view has a role="main" container too, but only a place panel labels it (with the
# place name).
_PLACE_PANEL = 'div[role="main"][aria-label]:has(h1)'
# /a/ and /a-/ pictures are account avatars: a reviewer's button must not pass for the header.
_HERO_PHOTO = (
    f'{_PLACE_PANEL} button:has(img[src*="googleusercontent.com"]'
    ':not([src*="googleusercontent.com/a/"]):not([src*="googleusercontent.com/a-/"]))'
)
_GALLERY_TILE = "a[data-photo-index]"
_CONSENT_BUTTON = 'form[action*="consent.google.com/save"] button >> visible=true'
_SEARCH_RESPONSES = ("/search?tbm=map",)
_PLACE_RESPONSES = ("/maps/preview/place",)

_XSSI_PREFIX = ")]}'"
_FEATURE_ID = re.compile(r"0x[0-9a-f]+:0x[0-9a-f]+")
_LINK_FEATURE_ID = re.compile(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)")
_COUNT = re.compile(r"\d+(?:[.,\s\u00a0\u202f]\d{3})*")
_PIN = re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)")
_VIEWPORT = re.compile(r"/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")
_PLACE_NAME = re.compile(r"/maps/place/([^/@?]+)")
_GOOGLE_HOST = re.compile(r"(?:www\.|maps\.)?google\.[a-z]{2,3}(?:\.[a-z]{2})?")
# The image options after the last "=". Photosphere crops carry decimals there
# ("=w211-h120-k-no-pi-0.11-ya274.73-ro0-fo100"), so the dot belongs to the alphabet.
_SIZE_SUFFIX = re.compile(r"=[A-Za-z0-9_.-]+$")
_BACKGROUND_URL = re.compile(r"url\(\s*[\"']?([^\"')]+)")
_RATING = re.compile(r"\d(?:[.,]\d)?")
_PHONE_TEXT = re.compile(r"\+?[\d\s().\-]{7,}")
_DURATION = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
_PRIVATE_USE = re.compile(r"[\ue000-\uf8ff]")

_TRACKING_PARAMS = frozenset(
    {
        "gclid",
        "gclsrc",
        "dclid",
        "gbraid",
        "wbraid",
        "fbclid",
        "msclkid",
        "yclid",
        "srsltid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "_ga",
        "_gl",
    }
)

# Positions inside one place array of a search or place response.
_P_RATING = 4
_P_WEBSITE = 7
_P_COORDINATES = 9
_P_FEATURE = 10
_P_NAME = 11
_P_CATEGORIES = 13
_P_ADDRESS_WITH_NAME = 18
_P_ADDRESS = 39
_P_PHONE = 178
_P_ADDRESS_PARTS = 183
_P_COUNTRY = 243
_P_PHOTO_LISTS = (37, 51, 72)
_PLACE_SEARCH_DEPTH = 4
_PHOTO_SEARCH_DEPTH = 3
# Media kinds (third value of a photo entry) that are not a flat picture of the property:
# 1 = Street View thumbnail, 10 = video poster, 11 = photosphere (a 2:1 panorama; the image
# server rejects a plain size suffix appended to its view parameters and answers the bare
# size with the whole equirectangular image). 12 = photo and 27 = photo imported from a
# booking channel are the kinds kept.
_NON_PHOTO_KINDS = frozenset({1, 10, 11})
_PHONE_INTERNATIONAL = 2

# Words that say what kind of place it is, or nothing at all: two names sharing only these
# are not the same property.
_GENERIC_WORDS = frozenset({
    "a", "al", "an", "and", "at", "by", "de", "del", "di", "du", "el", "for", "in", "la", "le",
    "les", "of", "on", "the", "to", "with",
    "apartment", "apartments", "aparthotel", "boutique", "condo", "condos", "guest",
    "guesthouse", "holiday", "home", "homes", "hostel", "hotel", "hotels", "house", "houses",
    "inn", "lodge", "lodging", "luxury", "private", "rental", "rentals", "residence",
    "residences", "resort", "resorts", "retreat", "room", "rooms", "spa", "stay", "stays",
    "suite", "suites", "vacation", "villa", "villas",
})  # fmt: skip


# ---------------------------------------------------------------- URLs


def _is_google_host(host: str) -> bool:
    return _GOOGLE_HOST.fullmatch(host.lower()) is not None


def unwrap_redirect(url: str) -> str:
    """Destination of a ``google.com/url?q=<destination>`` link; other URLs come back as they
    are. Accepts the relative (``/url?q=``) and protocol-relative spellings Google uses."""
    for _ in range(3):  # a redirect link can wrap another one
        absolute = url
        if url.startswith("//"):
            absolute = f"https:{url}"
        elif url.startswith("/url?"):
            absolute = f"{BASE_URL}{url}"
        parts = urlsplit(absolute)
        if not (_is_google_host(parts.hostname or "") and parts.path == "/url"):
            return url
        params = parse_qs(parts.query)
        target = next(
            (
                value
                for key in ("q", "url")
                for value in params.get(key, [])
                if value.startswith(("http://", "https://"))
            ),
            None,
        )
        if target is None:
            return url
        url = target
    return url


def clean_website(url: str | None) -> str | None:
    """The website a place links to: redirect unwrapped, tracking parameters (``utm_*``, click
    ids) removed, everything else untouched. None for links that are not a web address or that
    lead back to Google Search/Maps."""
    if not url or not url.strip():
        return None
    parts = urlsplit(unwrap_redirect(url.strip()))
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or "." not in host or _is_google_host(host):
        return None
    kept = [
        pair
        for pair in parts.query.split("&")
        if pair and not _is_tracking_param(unquote(pair.split("=", 1)[0]).lower())
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "&".join(kept), parts.fragment))


def _is_tracking_param(key: str) -> bool:
    return key.startswith("utm_") or key in _TRACKING_PARAMS


def search_url(text: str, language: str) -> str:
    return f"{BASE_URL}/maps/search/{quote(text, safe='')}?hl={quote(language, safe='')}"


def place_url(feature_id: str, name: str, language: str) -> str:
    """Canonical link of a place: the shortest ``data`` block Google Maps resolves, so the URL
    of a place is the same whichever result list it was found in."""
    return (
        f"{BASE_URL}/maps/place/{quote_plus(name)}/data=!4m2!3m1!1s{feature_id}"
        f"?hl={quote(language, safe='')}"
    )


def feature_id_to_cid(feature_id: str) -> str:
    """The decimal CID (``google.com/maps?cid=...``) of a feature id: its second half."""
    if _FEATURE_ID.fullmatch(feature_id) is None:
        raise ValueError(f"not a Google Maps feature id: {feature_id!r}")
    return str(int(feature_id.split(":")[1], 16))


@dataclass(frozen=True)
class PlaceRef:
    """What a place link says by itself."""

    feature_id: str
    name: str | None
    lat: float | None
    lng: float | None


def _coordinates(lat: Any, lng: Any) -> tuple[float, float] | None:
    if isinstance(lat, bool) or isinstance(lng, bool):
        return None
    if not isinstance(lat, (int, float, str)) or not isinstance(lng, (int, float, str)):
        return None
    try:
        latitude, longitude = float(lat), float(lng)
    except ValueError:
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    # Seven decimals (about a centimetre) is what Google publishes; anything beyond is
    # float noise from its responses.
    return round(latitude, 7), round(longitude, 7)


def parse_place_url(url: str) -> PlaceRef | None:
    """Feature id, name and coordinates from a ``/maps/place/`` link; None when the link names
    no feature id. The pin (``!3d..!4d..``) wins over ``@lat,lng``, which is only where the map
    viewport happens to be centred."""
    decoded = unquote(url)
    linked = _LINK_FEATURE_ID.search(decoded)
    feature = _FEATURE_ID.fullmatch(linked.group(1)) if linked is not None else None
    if feature is None:
        ftid = parse_qs(urlsplit(url).query).get("ftid", [""])[0]
        feature = _FEATURE_ID.fullmatch(ftid)
    if feature is None:
        return None
    position = None
    for pattern in (_PIN, _VIEWPORT):
        found = pattern.search(decoded)
        if found is not None:
            position = _coordinates(found.group(1), found.group(2))
            if position is not None:
                break
    name_part = _PLACE_NAME.search(urlsplit(url).path)
    name = unquote_plus(name_part.group(1)).strip() if name_part is not None else ""
    return PlaceRef(
        feature_id=feature.group(0),
        name=name or None,
        lat=position[0] if position else None,
        lng=position[1] if position else None,
    )


def _is_property_photo(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    # /a/ and /a-/ are account avatars (reviewers, owners).
    return host.endswith("googleusercontent.com") and not parts.path.startswith(("/a/", "/a-/"))


def large_photo_url(url: str) -> str:
    """The same Google-hosted photo bounded to ``_PHOTO_LONG_EDGE`` pixels on its long edge.
    The image server keeps the aspect ratio and never upscales, so smaller originals arrive at
    their own size."""
    base = _SIZE_SUFFIX.sub("", url)
    return f"{base}=w{_PHOTO_LONG_EDGE}-h{_PHOTO_LONG_EDGE}-k-no"


# ---------------------------------------------------------------- place data


@dataclass(frozen=True)
class PlaceData:
    """What one capture (a result card, a response, a place panel) says about a place."""

    name: str
    feature_id: str | None = None
    categories: tuple[str, ...] = ()
    address: str | None = None
    city: str | None = None
    region: str | None = None
    country_code: str | None = None
    lat: float | None = None
    lng: float | None = None
    rating: float | None = None
    review_count: int | None = None
    phone: str | None = None
    website: str | None = None
    photos: tuple[str, ...] = ()


def merge_places(first: PlaceData, *others: PlaceData) -> PlaceData:
    """Field by field, the first capture that has a value wins."""
    merged = first
    for other in others:
        updates = {
            item.name: getattr(other, item.name)
            for item in fields(PlaceData)
            if getattr(merged, item.name) in (None, ())
            and getattr(other, item.name) not in (None, ())
        }
        if updates:
            merged = replace(merged, **updates)
    return merged


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return re.sub(r"\s+", " ", _PRIVATE_USE.sub(" ", value)).strip() or None


def _property_type(place: PlaceData) -> PropertyType | None:
    """Our type from Google's categories, most specific first; where they are all vague
    ("Lodging", "Vacation rental", "Housing development") the place's own name decides."""
    for label in (*place.categories, place.name):
        kind = normalize_property_type(label)
        if kind is not None:
            return kind
    return None


def _country(place: PlaceData) -> str | None:
    if place.country_code:
        return place.country_code
    code = country_code_from_address(place.address)
    if code is None and place.address:
        # Gulf addresses are written "area - city - country".
        code = country_code(re.sub(r"\d", "", place.address.rsplit(" - ", 1)[-1]))
    return code


def to_listing(place: PlaceData, language: str) -> Listing:
    """The normalized listing for a place. Google's 0-5 rating becomes our 0-10 score."""
    if place.feature_id is None:
        raise SourceError(f"Google Maps place {place.name!r} came without a feature id")
    score = None
    if place.rating is not None and 0 <= place.rating <= 5:
        score = round(place.rating * 2, 1)
    return Listing(
        source="google_maps",
        source_id=place.feature_id,
        url=place_url(place.feature_id, place.name, language),
        name=place.name,
        property_type=_property_type(place),
        address=place.address,
        city=place.city,
        region=place.region,
        country_code=_country(place),
        lat=place.lat,
        lng=place.lng,
        review_score=score,
        review_count=place.review_count,
        phone=place.phone,
        website=place.website,
        photos=[Photo(url=url) for url in place.photos],
    )


def complete_listing(listing: Listing, place: PlaceData, gallery: list[str]) -> Listing:
    """``listing`` after its place was opened: empty fields are filled from ``place``, values
    the listing already has stay. The gallery, when it opened, replaces the handful of photos a
    result list carries (the two use different URLs for the same picture, so they cannot be
    merged without duplicates)."""
    fresh = to_listing(replace(place, feature_id=listing.source_id), _language_of(listing.url))
    updates: dict[str, Any] = {
        name: getattr(fresh, name)
        for name in (
            "property_type",
            "address",
            "city",
            "region",
            "country_code",
            "lat",
            "lng",
            "review_score",
            "review_count",
            "phone",
            "website",
        )
        if getattr(listing, name) is None and getattr(fresh, name) is not None
    }
    photos = [Photo(url=url) for url in gallery[:MAX_DETAIL_PHOTOS]]
    if photos:
        updates["photos"] = photos
    elif not listing.photos and fresh.photos:
        updates["photos"] = fresh.photos
    updates["detail_fetched"] = True
    return listing.model_copy(update=updates)


def _language_of(url: str) -> str:
    return parse_qs(urlsplit(url).query).get("hl", [_LOOKUP_LANGUAGE])[0] or _LOOKUP_LANGUAGE


# ---------------------------------------------------------------- responses


def _at(node: Any, *path: int) -> Any:
    """``node[i][j]...`` through nested lists; None as soon as a level is missing."""
    for index in path:
        if not isinstance(node, list) or index >= len(node):
            return None
        node = node[index]
    return node


def _is_place_node(node: Any) -> bool:
    if not isinstance(node, list) or len(node) <= _P_NAME:
        return False
    feature, name = node[_P_FEATURE], node[_P_NAME]
    return (
        isinstance(feature, str)
        and _FEATURE_ID.fullmatch(feature) is not None
        and isinstance(name, str)
        and bool(name.strip())
    )


def _place_nodes(node: Any, depth: int = 0) -> Iterator[list[Any]]:
    if _is_place_node(node):
        yield node
    elif isinstance(node, list) and depth < _PLACE_SEARCH_DEPTH:
        for child in node:
            yield from _place_nodes(child, depth + 1)


def _photo_nodes(node: Any, depth: int = 0) -> Iterator[list[Any]]:
    if not isinstance(node, list):
        return
    if len(node) > 6 and isinstance(_at(node, 6, 0), str):
        yield node
    elif depth < _PHOTO_SEARCH_DEPTH:
        for child in node:
            yield from _photo_nodes(child, depth + 1)


def _payload_photos(place: list[Any]) -> tuple[str, ...]:
    """Photos of the place itself, header photo first: no Street View thumbnails, no
    photospheres, no video posters, each picture once."""
    seen: dict[str, str] = {}
    for position in _P_PHOTO_LISTS:
        for entry in _photo_nodes(_at(place, position)):
            url = entry[6][0]
            if entry[2] in _NON_PHOTO_KINDS or not _is_property_photo(url):
                continue
            seen.setdefault(_SIZE_SUFFIX.sub("", url), large_photo_url(url))
    return tuple(seen.values())


def _payload_phone(place: list[Any]) -> str | None:
    """The number in international notation when Google gives one (it shows the national
    notation to visitors from the same country), else as displayed."""
    variants = _at(place, _P_PHONE, 0, 1)
    if isinstance(variants, list):
        for variant in variants:
            if _at(variant, 1) == _PHONE_INTERNATIONAL and _clean_text(_at(variant, 0)):
                return _clean_text(_at(variant, 0))
    return _clean_text(_at(place, _P_PHONE, 0, 0))


def _payload_address(place: list[Any]) -> str | None:
    address = _clean_text(_at(place, _P_ADDRESS))
    if address is None:
        lines = _at(place, 2)
        if isinstance(lines, list):
            address = ", ".join(line for line in map(_clean_text, lines) if line) or None
    return address or _clean_text(_at(place, _P_ADDRESS_WITH_NAME))


def _payload_place(place: list[Any]) -> PlaceData:
    # Address parts: [neighbourhood, street, street, locality, postal code, region, country].
    parts = _at(place, _P_ADDRESS_PARTS, 1)
    locality, region = _clean_text(_at(parts, 3)), _clean_text(_at(parts, 5))
    country = _clean_text(_at(place, _P_COUNTRY)) or _clean_text(_at(parts, 6))
    position = _coordinates(_at(place, _P_COORDINATES, 2), _at(place, _P_COORDINATES, 3))
    rating, count = _at(place, _P_RATING, 7), _at(place, _P_RATING, 8)
    categories = _at(place, _P_CATEGORIES)
    website = _at(place, _P_WEBSITE, 0)
    return PlaceData(
        name=place[_P_NAME].strip(),
        feature_id=place[_P_FEATURE],
        categories=tuple(
            text
            for text in map(_clean_text, categories if isinstance(categories, list) else [])
            if text
        ),
        address=_payload_address(place),
        city=locality or region,
        region=region,
        country_code=country.upper() if country and re.fullmatch(r"[A-Za-z]{2}", country) else None,
        lat=position[0] if position else None,
        lng=position[1] if position else None,
        rating=(
            float(rating)
            if isinstance(rating, (int, float)) and not isinstance(rating, bool)
            else None
        ),
        review_count=count if isinstance(count, int) and not isinstance(count, bool) else None,
        phone=_payload_phone(place),
        website=clean_website(website) if isinstance(website, str) else None,
        photos=_payload_photos(place),
    )


def parse_payload(text: str) -> list[PlaceData]:
    """Places in one response of the page's own API: a ``/search?tbm=map`` result page (list
    or single place) or a ``/maps/preview/place`` response. Each place once, in list order.
    Raises SourceError when the text is not the JSON these endpoints answer with."""
    body = text.lstrip()
    if body.startswith(_XSSI_PREFIX):
        body = body[len(_XSSI_PREFIX) :]
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise SourceError(f"Google Maps response is not JSON: {exc}") from exc
    places: dict[str, PlaceData] = {}
    for node in _place_nodes(data):
        places.setdefault(node[_P_FEATURE], _payload_place(node))
    return list(places.values())


# ---------------------------------------------------------------- markup


def _attr(tag: Tag, name: str) -> str:
    value = tag.get(name)
    if value is None:
        return ""
    return value if isinstance(value, str) else " ".join(value)


def _row_text(tag: Tag) -> str | None:
    """Visible text of a panel row without its icon glyphs."""
    return _clean_text(" ".join(tag.find_all(string=True)))


def parse_rating_label(label: str) -> tuple[float | None, int | None]:
    """``"4.1 stars 49 Reviews"`` -> (4.1, 49). Words are ignored: the first one-digit number
    (with an optional decimal, dot or comma) is the rating, every digit after it the count, so
    ``"4,8 étoiles 1 845 avis"`` reads (4.8, 1845) and ``"4.9 stars"`` reads (4.9, None)."""
    found = _RATING.search(label)
    if found is None:
        return None, None
    rating = float(found.group(0).replace(",", "."))
    if rating > 5:
        return None, None
    digits = "".join(re.findall(r"\d+", label[found.end() :]))
    return rating, int(digits) if digits else None


def _card_rating(scope: Tag) -> tuple[float | None, int | None]:
    for item in scope.select('[role="img"][aria-label]'):
        rating, count = parse_rating_label(_attr(item, "aria-label"))
        if rating is not None and count is not None:
            return rating, count
    return None, None


def _card_website(scope: Tag) -> str | None:
    """The one link on a card that leaves Google is its website button."""
    for anchor in scope.select("a[href]"):
        website = clean_website(_attr(anchor, "href"))
        if website is not None:
            return website
    return None


def parse_search_cards(feed_html: str) -> list[PlaceData]:
    """The places of a result list in display order, each once (Google repeats promoted
    places), with what their cards show: name, pin, rating and website link."""
    soup = BeautifulSoup(feed_html, "html.parser")
    cards: dict[str, PlaceData] = {}
    for link in soup.select('a[href*="/maps/place/"]'):
        ref = parse_place_url(_attr(link, "href"))
        if ref is None or ref.feature_id in cards:
            continue
        name = _clean_text(_attr(link, "aria-label")) or ref.name
        if name is None:
            continue
        scope = link.find_parent(attrs={"role": "article"}) or link.parent
        rating, count = _card_rating(scope) if scope is not None else (None, None)
        cards[ref.feature_id] = PlaceData(
            name=name,
            feature_id=ref.feature_id,
            lat=ref.lat,
            lng=ref.lng,
            rating=rating,
            review_count=count,
            website=_card_website(scope) if scope is not None else None,
        )
    return list(cards.values())


def _panel_rating(main: Tag) -> tuple[float | None, int | None]:
    """The header shows the rating and the review count as two labels in a row ("4.4 stars",
    "16 reviews"). A label carrying both belongs to something further down (the histogram, a
    similar place), which means the header has no rating."""
    labels = [_attr(item, "aria-label") for item in main.select('[role="img"][aria-label]')]
    for index, label in enumerate(labels):
        if not re.search(r"\d", label):
            continue
        rating, extra = parse_rating_label(label)
        if rating is None or extra is not None or index + 1 >= len(labels):
            return None, None
        counts = _COUNT.findall(labels[index + 1])
        if len(counts) != 1:
            return rating, None
        return rating, int(re.sub(r"\D", "", counts[0]))
    return None, None


def _panel_phone(main: Tag) -> str | None:
    row = main.select_one('[data-item-id^="phone:tel:"]')
    if row is None:
        return None
    dialable = _attr(row, "data-item-id").removeprefix("phone:tel:").strip()
    if dialable.startswith("+"):
        shown = next(
            (
                text.strip()
                for text in row.find_all(string=True)
                if text.strip().startswith("+") and _PHONE_TEXT.fullmatch(text.strip())
            ),
            None,
        )
        return shown or dialable
    for text in row.find_all(string=True):
        if _PHONE_TEXT.fullmatch(text.strip()):
            return text.strip()
    return dialable or None


def parse_place_panel(panel_html: str) -> PlaceData | None:
    """A place panel read by its stable hooks: the heading, the ``data-item-id`` rows, the
    category button and the header photo. None when the markup holds no place panel."""
    soup = BeautifulSoup(panel_html, "html.parser")
    main = soup.select_one('div[role="main"][aria-label]') or soup
    heading = main.select_one("h1")
    name = _row_text(heading) if heading is not None else None
    if name is None:
        return None
    address = main.select_one('[data-item-id="address"]')
    website = main.select_one('a[data-item-id="authority"][href]')
    category = main.select_one('button[jsaction*="category"]')
    category_text = _row_text(category) if category is not None else None
    hero = next(
        (
            _attr(image, "src")
            for image in main.select("button img[src]")
            if _is_property_photo(_attr(image, "src"))
        ),
        None,
    )
    rating, count = _panel_rating(main)
    return PlaceData(
        name=name,
        categories=(category_text,) if category_text else (),
        address=_row_text(address) if address is not None else None,
        rating=rating,
        review_count=count,
        phone=_panel_phone(main),
        website=clean_website(_attr(website, "href")) if website is not None else None,
        photos=(large_photo_url(hero),) if hero else (),
    )


def parse_gallery_photos(gallery_html: str, limit: int = MAX_DETAIL_PHOTOS) -> list[str]:
    """Photo URLs of an opened photo gallery in display order, at the large size: videos (tiles
    that show a duration) are skipped, each picture is listed once."""
    soup = BeautifulSoup(gallery_html, "html.parser")
    photos: dict[str, str] = {}
    for tile in soup.select(_GALLERY_TILE):
        if any(_DURATION.fullmatch(text.strip()) for text in tile.find_all(string=True)):
            continue
        styled = tile.select_one('[style*="background-image"]')
        found = _BACKGROUND_URL.search(_attr(styled, "style")) if styled is not None else None
        if found is None or not _is_property_photo(found.group(1)):
            continue
        photos.setdefault(_SIZE_SUFFIX.sub("", found.group(1)), large_photo_url(found.group(1)))
        if len(photos) >= limit:
            break
    return list(photos.values())


# ---------------------------------------------------------------- name matching


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", _fold(text).replace("'", "").replace("\u2019", ""))


def name_tokens(name: str, ignore: str = "") -> list[str]:
    """The words of ``name`` that identify the property: accents and case folded, without
    generic words (villa, hotel, resort, the, and, ...) and without the words of ``ignore``
    (the area searched in, which says where a place is and not which one it is)."""
    skip = _GENERIC_WORDS | set(_words(ignore))
    return list(dict.fromkeys(word for word in _words(name) if word not in skip))


def name_similarity(wanted: str, found: str, near: str = "") -> float:
    """0..1: how surely two names mean the same property.

    Evidence is the identifying words only (``name_tokens``). One name's words must all occur
    in the other's - "Kayu Raja" and "Kayu Merah" share a word and are different places. The
    words the longer name adds ("... At The Former Versace Mansion") then count against the
    match, the less the more words agree: with ``s`` shared and ``e`` extra words the score is
    ``s*s / (s*s + e)``. Names that spell the same words differently ("Kayumanis",
    "Kayu Manis") score 1. Names made of generic words only match nothing but themselves.
    """
    for ignore in (near, ""):
        first, second = name_tokens(wanted, ignore), name_tokens(found, ignore)
        if first and second:
            break
    else:
        return 1.0 if _words(wanted) and _words(wanted) == _words(found) else 0.0
    if "".join(first) == "".join(second):
        return 1.0
    one, other = set(first), set(second)
    shared = len(one & other)
    if shared != len(one) and shared != len(other):
        return 0.0
    extra = len(one | other) - shared
    return shared * shared / (shared * shared + extra)


def names_match(wanted: str, found: str, near: str = "") -> bool:
    """True when ``found`` clearly names the property ``wanted``. At ``MATCH_THRESHOLD`` a
    one-word name tolerates no extra word ("Kayu" is not "Kayu Merah"), a two-word name up to
    three ("Casa Casuarina" / "The Villa Casa Casuarina At The Former Versace Mansion")."""
    return name_similarity(wanted, found, near) >= MATCH_THRESHOLD


def best_match(wanted: str, candidates: list[PlaceData], near: str = "") -> PlaceData | None:
    """The candidate whose name matches ``wanted`` best (the earlier one on a tie), None when
    none matches."""
    best: PlaceData | None = None
    best_score = 0.0
    for candidate in candidates:
        score = name_similarity(wanted, candidate.name, near)
        if score >= MATCH_THRESHOLD and score > best_score:
            best, best_score = candidate, score
    return best


# ---------------------------------------------------------------- driving the browser


class _ResponseTap:
    """Keeps the text of the page's own API responses while open. The session's
    ``capture_json`` cannot be used here: these responses start with an anti-JSON prefix."""

    def __init__(self, page: Any, needles: tuple[str, ...]) -> None:
        self.page = page
        self.needles = needles
        self.bodies: list[str] = []
        self._parsed = 0
        self._places: dict[str, PlaceData] = {}

    def _on_response(self, response: Any) -> None:
        if not any(needle in response.url for needle in self.needles):
            return
        try:
            self.bodies.append(response.text())
        except Exception:  # redirects and requests aborted by a navigation have no body
            log.debug("no body for %s", response.url, exc_info=True)

    def __enter__(self) -> _ResponseTap:
        self.page.on("response", self._on_response)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.page.remove_listener("response", self._on_response)

    def places(self) -> dict[str, PlaceData]:
        """Places of every response so far, by feature id. A response that does not parse is
        logged and skipped: its places are then read from their panels instead."""
        while self._parsed < len(self.bodies):
            body = self.bodies[self._parsed]
            self._parsed += 1
            try:
                parsed = parse_payload(body)
            except SourceError as exc:
                log.warning("skipping a Google Maps response: %s", exc)
                continue
            for place in parsed:
                if place.feature_id is not None:
                    self._places.setdefault(place.feature_id, place)
        return dict(self._places)


@dataclass
class _Visit:
    """Everything one result page gave: what was shown and what the page fetched."""

    url: str
    kind: Literal["list", "place", "nothing"]
    feed_html: str | None = None
    panel_html: str | None = None
    landed_url: str | None = None
    payloads: list[str] = field(default_factory=list)
    places: dict[str, PlaceData] = field(default_factory=dict)

    def raw(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "kind": self.kind,
            "landed_url": self.landed_url,
            "feed_html": self.feed_html,
            "panel_html": self.panel_html,
            "payloads": self.payloads,
        }


def _is_consent_url(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() == "consent.google.com"


def _pass_consent(page: Any, ctx: SourceContext) -> None:
    """Answer Google's cookie-consent page the way a visitor does: press its first visible
    button ("Reject all"; "Accept all" where that is the only one) once and go on."""
    if not _is_consent_url(page.url):
        return
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    consent_url = page.url
    button = page.locator(_CONSENT_BUTTON).first
    if button.count() == 0:
        raise BlockedError("Google's consent page shows no reject/accept button", url=consent_url)
    ctx.browser.pause(page)
    button.click()
    try:
        page.wait_for_url(lambda url: not _is_consent_url(url), timeout=_CONSENT_TIMEOUT_MS)
        page.wait_for_load_state("domcontentloaded")
    except PlaywrightTimeout as exc:
        raise BlockedError(
            "Google's consent page did not go away after answering it", url=consent_url
        ) from exc
    reason = ctx.browser.block_reason(page)
    if reason is not None:
        raise BlockedError(f"{reason}: {page.url}", url=page.url)


def _outer_html(page: Any, selector: str) -> str:
    html = page.locator(selector).first.evaluate("element => element.outerHTML")
    if not isinstance(html, str):
        raise SourceError(f"Google Maps: {selector} has no markup")
    return html


def _scroll_feed(page: Any, ctx: SourceContext, limit: int) -> str:
    """Scroll the result list until ``limit`` places are loaded, the end-of-list note shows or
    the list stops growing. Returns the list's markup."""
    box = page.locator(_FEED).first.bounding_box()
    if box is not None:
        # The wheel scrolls whatever is under the pointer.
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    loaded, stalled = -1, 0
    while True:
        html = _outer_html(page, _FEED)
        count = len(parse_search_cards(html))
        if count >= limit or _END_OF_LIST in html:
            return html
        stalled = stalled + 1 if count == loaded else 0
        if stalled >= _STALL_ROUNDS:
            return html
        loaded = count
        ctx.browser.scroll(page, steps=2, pixels=_SCROLL_PIXELS)


def _await_places(
    page: Any, tap: _ResponseTap, wanted: list[str], *, at_least_one: bool = False
) -> dict[str, PlaceData]:
    """The responses' places, after giving a response still under way (the one of the last
    scroll, the one behind a panel) time to arrive."""
    waited = 0.0
    while True:
        places = tap.places()
        complete = all(feature_id in places for feature_id in wanted)
        if waited >= _PAYLOAD_WAIT_S or (complete and (places or not at_least_one)):
            return places
        page.wait_for_timeout(500)
        waited += 0.5


def _visit_results(page: Any, ctx: SourceContext, text: str, language: str, limit: int) -> _Visit:
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    visit = _Visit(url=search_url(text, language), kind="nothing")
    with _ResponseTap(page, _SEARCH_RESPONSES) as tap:
        ctx.browser.goto(page, visit.url)
        _pass_consent(page, ctx)
        try:
            page.wait_for_selector(f"{_FEED}, {_PLACE_PANEL}", timeout=_RESULTS_TIMEOUT_MS)
        except PlaywrightTimeout:
            log.info("Google Maps showed neither a result list nor a place for %r", text)
        wanted: list[str] = []
        if page.locator(_FEED).count() > 0:
            visit.kind = "list"
            visit.feed_html = _scroll_feed(page, ctx, limit)
            wanted = [
                card.feature_id
                for card in parse_search_cards(visit.feed_html)[:limit]
                if card.feature_id is not None
            ]
        elif page.locator(_PLACE_PANEL).count() > 0:
            visit.kind = "place"
            ctx.browser.pause(page)
            visit.panel_html = _outer_html(page, _PLACE_PANEL)
        visit.places = _await_places(page, tap, wanted, at_least_one=visit.kind == "place")
        visit.landed_url = page.url
        visit.payloads = list(tap.bodies)
    if visit.kind == "nothing" and (visit.places or not visit.payloads):
        raise SourceError(
            f"Google Maps search for {text!r} showed neither a result list nor a place panel "
            f"({len(visit.payloads)} search responses, {len(visit.places)} places in them); "
            "the page layout changed"
        )
    return visit


def _open_gallery(page: Any, ctx: SourceContext) -> str | None:
    """Open the photo gallery from the header photo, as a visitor does, and return its markup.
    None for places without photos and for places whose header opens something else (a single
    photo, Street View)."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    hero = page.locator(_HERO_PHOTO).first
    if hero.count() == 0:
        return None
    ctx.browser.pause(page)
    hero.click()
    try:
        page.wait_for_selector(_GALLERY_TILE, timeout=_GALLERY_TIMEOUT_MS)
    except PlaywrightTimeout:
        log.info("no photo gallery opened for %s", page.url)
        return None
    ctx.browser.pause(page)
    return str(
        page.eval_on_selector_all(
            _GALLERY_TILE, "tiles => tiles.map(tile => tile.outerHTML).join('\\n')"
        )
    )


def _read_place(
    page: Any, ctx: SourceContext, feature_id: str, url: str, *, gallery: bool
) -> tuple[PlaceData, list[str]]:
    """Open a place and read it: its response first, its panel for what that lacks; with
    ``gallery`` also the photo gallery. The capture is saved once."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    with _ResponseTap(page, _PLACE_RESPONSES) as tap:
        ctx.browser.goto(page, url)
        _pass_consent(page, ctx)
        try:
            page.wait_for_selector(_PLACE_PANEL, timeout=_RESULTS_TIMEOUT_MS)
        except PlaywrightTimeout as exc:
            raise SourceError(f"Google Maps showed no place panel for {url}") from exc
        ctx.browser.pause(page)
        panel_html = _outer_html(page, _PLACE_PANEL)
        record = _await_places(page, tap, [feature_id]).get(feature_id)
        payloads = list(tap.bodies)
    gallery_html = _open_gallery(page, ctx) if gallery else None
    ctx.save_raw(
        f"place_{feature_id}.json",
        {"url": url, "panel_html": panel_html, "gallery_html": gallery_html, "payloads": payloads},
    )
    panel = parse_place_panel(panel_html)
    if panel is None:
        raise SourceError(f"Google Maps place panel of {url} has no heading")
    place = merge_places(record, panel) if record is not None else panel
    photos = parse_gallery_photos(gallery_html) if gallery_html is not None else []
    return replace(place, feature_id=feature_id), photos


def _single_place(visit: _Visit, page: Any) -> PlaceData:
    """The place of a search that landed on a panel: the response's place of that name (else
    its only one), completed from the panel."""
    panel = parse_place_panel(visit.panel_html or "")
    if panel is None:
        raise SourceError(f"Google Maps place panel of {visit.url} has no heading")
    records = list(visit.places.values())
    record = next((item for item in records if item.name == panel.name), None)
    if record is None and len(records) == 1:
        record = records[0]
    if record is not None:
        return merge_places(record, panel)
    # Without a response the feature id is only in the address bar, once Maps rewrote it.
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    try:
        page.wait_for_url(re.compile(r"/maps/place/.*!1s0x"), timeout=_RESULTS_TIMEOUT_MS)
    except PlaywrightTimeout as exc:
        raise SourceError(
            f"Google Maps gave no feature id for the place shown at {visit.url}"
        ) from exc
    ref = parse_place_url(page.url)
    if ref is None:
        raise SourceError(f"Google Maps gave no feature id for the place shown at {visit.url}")
    return replace(panel, feature_id=ref.feature_id, lat=ref.lat, lng=ref.lng)


class GoogleMapsSource(Source):
    name: ClassVar[SourceName] = "google_maps"

    def search(self, query: SearchQuery, ctx: SourceContext) -> list[Listing]:
        text = f"{query.keywords or DEFAULT_KEYWORDS} in {query.location}"
        page = ctx.browser.new_page()
        try:
            visit = _visit_results(page, ctx, text, query.language, query.limit)
            ctx.save_raw(f"search_{text}.json", visit.raw())
            if visit.kind == "nothing":
                return []
            if visit.kind == "place":
                return [to_listing(_single_place(visit, page), query.language)]
            cards = parse_search_cards(visit.feed_html or "")[: query.limit]
            if not cards:
                raise SourceError(
                    f"Google Maps result list for {text!r} holds no /maps/place/ links"
                )
            listings: list[Listing] = []
            for card in cards:
                listings.append(to_listing(self._complete(card, visit, page, ctx), query.language))
            return listings
        finally:
            page.close()

    def detail(self, listing: Listing, ctx: SourceContext) -> Listing:
        if _FEATURE_ID.fullmatch(listing.source_id) is None:
            raise SourceError(f"{listing.lead_id} is not a Google Maps place (no feature id)")
        url = place_url(listing.source_id, listing.name, _language_of(listing.url))
        page = ctx.browser.new_page()
        try:
            place, gallery = _read_place(page, ctx, listing.source_id, url, gallery=True)
        finally:
            page.close()
        return complete_listing(listing, place, gallery)

    def find_place(self, name: str, near: str, ctx: SourceContext) -> Listing | None:
        """The Google Maps place of the property called ``name`` in or near ``near``; None
        unless a result's name clearly matches (``names_match``)."""
        text = f"{name} {near}".strip()
        page = ctx.browser.new_page()
        try:
            # The first page of results is enough: a place that does not rank there for its
            # own name is not a match to trust.
            visit = _visit_results(page, ctx, text, _LOOKUP_LANGUAGE, limit=1)
            ctx.save_raw(f"find_{text}.json", visit.raw())
            if visit.kind == "nothing":
                return None
            if visit.kind == "place":
                place = _single_place(visit, page)
                if not names_match(name, place.name, near):
                    return None
                return to_listing(place, _LOOKUP_LANGUAGE)
            # The list renders about ten cards at first; the response behind it already
            # names the whole first page.
            candidates = parse_search_cards(visit.feed_html or "")
            listed = {candidate.feature_id for candidate in candidates}
            candidates += [
                place for place in visit.places.values() if place.feature_id not in listed
            ]
            card = best_match(name, candidates, near)
            if card is None:
                return None
            return to_listing(self._complete(card, visit, page, ctx), _LOOKUP_LANGUAGE)
        finally:
            page.close()

    @staticmethod
    def _complete(card: PlaceData, visit: _Visit, page: Any, ctx: SourceContext) -> PlaceData:
        """A listed place with all its fields: from the search responses, else - when they did
        not cover it - from its own panel, opened after a pause."""
        if card.feature_id is None:
            raise SourceError(f"Google Maps result card {card.name!r} has no feature id")
        record = visit.places.get(card.feature_id)
        if record is not None:
            return merge_places(record, card)
        log.info("no search response covered %s; opening its panel", card.name)
        ctx.browser.pause(page)
        url = place_url(card.feature_id, card.name, _language_of(visit.url))
        place, _ = _read_place(page, ctx, card.feature_id, url, gallery=False)
        return merge_places(place, card)
