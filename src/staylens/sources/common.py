"""Normalization shared by every source adapter: room kinds, property types, country codes."""

from __future__ import annotations

import re
import unicodedata

from staylens.schemas.leads import PropertyType, RoomKind

# Checked in order; every alternative must start a word, so "spa" does not fire on
# "spacious" and "sea" not on "seating". Specific rooms come before the generic "room", and
# words that name the building itself before "view" ("Exterior view" is an exterior).
_ROOM_WORDS: tuple[tuple[RoomKind, str], ...] = (
    ("bathroom", r"bath|shower|toilet|restroom|washroom"),
    ("kitchen", r"kitchen|pantry|cooking"),
    ("dining", r"dining|restaurant|breakfast|meal|bar\b|barbecue|bbq"),
    ("living", r"living|lounge|sitting|seating|sofa|tv room"),
    ("pool", r"pool|swimming|jacuzzi|hot tub|plunge|whirlpool"),
    ("garden", r"garden|yard|backyard|lawn|courtyard"),
    ("exterior", r"exterior|facade|façade|entrance|building|aerial"),
    (
        "amenity",
        r"gym|fitness|spa\b|sauna|massage|lobby|reception|front ?desk|playground|kids|game|"
        r"tennis|golf|facilit|parking",
    ),
    (
        "view",
        r"view|seaview|beach|sea\b|seaside|ocean|mountain|sunset|landscape|surrounding|lake",
    ),
    ("exterior", r"front|outdoor|terrace|balcony|patio|rooftop|property"),
    ("bedroom", r"bedroom|beds?\b|suite|guest ?room|room"),
)
_ROOM_RULES = tuple((kind, re.compile(rf"\b(?:{words})")) for kind, words in _ROOM_WORDS)


def classify_room(caption: str | None) -> RoomKind | None:
    """Room kind suggested by a photo caption or category label; None when it says nothing."""
    if not caption:
        return None
    text = caption.lower()
    for kind, pattern in _ROOM_RULES:
        if pattern.search(text):
            return kind
    return None


_TYPE_RULES: tuple[tuple[PropertyType, tuple[str, ...]], ...] = (
    ("villa", ("villa",)),
    ("resort", ("resort",)),
    ("apartment", ("apartment", "apartement", "condo", "flat", "serviced residence", "penthouse")),
    ("guesthouse", ("guest house", "guesthouse", "bed and breakfast", "b&b", "homestay", "inn")),
    ("hostel", ("hostel", "capsule")),
    ("house", ("house", "home", "cottage", "chalet", "bungalow", "cabin", "lodge", "townhouse")),
    ("hotel", ("hotel", "motel", "ryokan", "riad")),
)


def normalize_property_type(text: str | None) -> PropertyType | None:
    """Our property type for a source's accommodation-type label; None when unknown."""
    if not text:
        return None
    lowered = text.lower()
    for kind, needles in _TYPE_RULES:
        if any(needle in lowered for needle in needles):
            return kind
    return None


_COUNTRIES: dict[str, str] = {
    "afghanistan": "AF", "albania": "AL", "algeria": "DZ", "andorra": "AD", "angola": "AO",
    "argentina": "AR", "armenia": "AM", "australia": "AU", "austria": "AT", "azerbaijan": "AZ",
    "bahamas": "BS", "bahrain": "BH", "bangladesh": "BD", "barbados": "BB", "belarus": "BY",
    "belgium": "BE", "belize": "BZ", "bhutan": "BT", "bolivia": "BO",
    "bosnia and herzegovina": "BA", "botswana": "BW", "brazil": "BR", "brunei": "BN",
    "bulgaria": "BG", "cambodia": "KH", "cameroon": "CM", "canada": "CA", "chile": "CL",
    "china": "CN", "colombia": "CO", "costa rica": "CR", "croatia": "HR", "cuba": "CU",
    "cyprus": "CY", "czechia": "CZ", "czech republic": "CZ", "denmark": "DK",
    "dominican republic": "DO", "ecuador": "EC", "egypt": "EG", "el salvador": "SV",
    "estonia": "EE", "ethiopia": "ET", "fiji": "FJ", "finland": "FI", "france": "FR",
    "georgia": "GE", "germany": "DE", "ghana": "GH", "greece": "GR", "guatemala": "GT",
    "honduras": "HN", "hong kong": "HK", "hungary": "HU", "iceland": "IS", "india": "IN",
    "indonesia": "ID", "iran": "IR", "iraq": "IQ", "ireland": "IE", "israel": "IL",
    "italy": "IT", "jamaica": "JM", "japan": "JP", "jordan": "JO", "kazakhstan": "KZ",
    "kenya": "KE", "kuwait": "KW", "kyrgyzstan": "KG", "laos": "LA", "latvia": "LV",
    "lebanon": "LB", "liechtenstein": "LI", "lithuania": "LT", "luxembourg": "LU",
    "macau": "MO", "macao": "MO", "madagascar": "MG", "malaysia": "MY", "maldives": "MV",
    "malta": "MT", "mauritius": "MU", "mexico": "MX", "moldova": "MD", "monaco": "MC",
    "mongolia": "MN", "montenegro": "ME", "morocco": "MA", "mozambique": "MZ",
    "myanmar": "MM", "namibia": "NA", "nepal": "NP", "netherlands": "NL", "the netherlands": "NL",
    "new zealand": "NZ", "nicaragua": "NI", "nigeria": "NG", "north macedonia": "MK",
    "norway": "NO", "oman": "OM", "pakistan": "PK", "panama": "PA", "paraguay": "PY",
    "peru": "PE", "philippines": "PH", "poland": "PL", "portugal": "PT", "puerto rico": "PR",
    "qatar": "QA", "romania": "RO", "russia": "RU", "rwanda": "RW", "san marino": "SM",
    "saudi arabia": "SA", "kingdom of saudi arabia": "SA", "senegal": "SN", "serbia": "RS",
    "seychelles": "SC", "singapore": "SG", "slovakia": "SK", "slovenia": "SI",
    "south africa": "ZA", "south korea": "KR", "korea": "KR", "republic of korea": "KR",
    "spain": "ES", "sri lanka": "LK", "sweden": "SE", "switzerland": "CH", "taiwan": "TW",
    "tanzania": "TZ", "thailand": "TH", "tunisia": "TN", "turkey": "TR", "turkiye": "TR",
    "uganda": "UG", "ukraine": "UA", "united arab emirates": "AE", "uae": "AE",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB", "england": "GB",
    "scotland": "GB", "wales": "GB", "northern ireland": "GB", "united states": "US",
    "united states of america": "US", "usa": "US", "uruguay": "UY", "uzbekistan": "UZ",
    "vanuatu": "VU", "venezuela": "VE", "vietnam": "VN", "viet nam": "VN", "zambia": "ZM",
    "zimbabwe": "ZW",
}  # fmt: skip


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", plain.lower().replace(".", "")).strip()


def country_code(name: str | None) -> str | None:
    """ISO 3166-1 alpha-2 code for an English country name (or a code), None when unknown."""
    if not name:
        return None
    folded = _fold(name)
    if folded in _COUNTRIES:
        return _COUNTRIES[folded]
    if re.fullmatch(r"[a-z]{2}", folded) and folded.upper() in set(_COUNTRIES.values()):
        return folded.upper()
    return None


def country_code_from_address(address: str | None) -> str | None:
    """Country code read from the last comma-separated part of a postal address."""
    if not address:
        return None
    parts = [part.strip() for part in address.split(",") if part.strip()]
    for part in reversed(parts[-2:]):
        code = country_code(re.sub(r"\d", "", part))
        if code:
            return code
    return None
