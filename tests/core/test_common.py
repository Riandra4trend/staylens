"""Normalization shared by the source adapters."""

from __future__ import annotations

import pytest

from staylens.sources.common import (
    classify_room,
    country_code,
    country_code_from_address,
    normalize_property_type,
)


@pytest.mark.parametrize(
    ("caption", "room"),
    [
        ("Exterior view", "exterior"),
        ("Sea view from the balcony", "view"),
        ("Spacious bedroom", "bedroom"),
        ("Seating area", "living"),
        ("Outdoor space", "exterior"),
        ("Spa", "amenity"),
        ("Facilities", "amenity"),
        ("Swimming pool [outdoor]", "pool"),
        ("Pool view", "pool"),
        ("Bar", "dining"),
        ("Barbecue area", "dining"),
        ("Bathtub", "bathroom"),
        ("Kitchenette", "kitchen"),
        ("Deluxe Room", "bedroom"),
        ("2 queen beds", "bedroom"),
        ("Balcony/terrace", "exterior"),
        ("Garden", "garden"),
        ("Lobby", "amenity"),
        ("Backyard", "garden"),
        ("Front desk [24-hour]", "amenity"),
        ("Seaview", "view"),
        ("Minibar in the suite", "bedroom"),
    ],
)
def test_room_kind_from_a_caption(caption: str, room: str) -> None:
    assert classify_room(caption) == room


@pytest.mark.parametrize("caption", [None, "", "Nearby attraction", "Map", "Embarrassed host"])
def test_captions_that_name_no_room(caption: str | None) -> None:
    assert classify_room(caption) is None


@pytest.mark.parametrize(
    ("label", "kind"),
    [
        ("Entire villa", "villa"),
        ("Private Villa Resort", "villa"),
        ("Serviced apartment", "apartment"),
        ("Guest house / B&B", "guesthouse"),
        ("Capsule hotel", "hostel"),
        ("Holiday home", "house"),
        ("Resort", "resort"),
        ("Hotel", "hotel"),
        ("Boat", None),
        (None, None),
    ],
)
def test_property_type_from_a_source_label(label: str | None, kind: str | None) -> None:
    assert normalize_property_type(label) == kind


def test_country_codes_from_names_and_addresses() -> None:
    assert country_code("Türkiye") == "TR"
    assert country_code("United Arab Emirates") == "AE"
    assert country_code("gr") == "GR"
    assert country_code("Atlantis") is None
    assert country_code_from_address("Jl. Raya 12, Seminyak, Bali 80361, Indonesia") == "ID"
    assert country_code_from_address("12 High St, London W1 4AB, UK") == "GB"
    assert country_code_from_address("Kanalia, Mikonos 846 00, Greece") == "GR"
    assert country_code_from_address("Somewhere without a country") is None
