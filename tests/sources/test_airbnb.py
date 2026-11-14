"""Airbnb adapter: parsers against trimmed real captures, and the paging loop against a fake
browser that serves those captures."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest

from staylens.config import AppConfig
from staylens.errors import SourceError
from staylens.fetch.browser import BrowserSession, CapturedResponse
from staylens.fetch.http import HttpFetcher
from staylens.schemas.leads import Listing, SearchQuery
from staylens.sources.airbnb import (
    AirbnbSource,
    build_search_url,
    decode_listing_id,
    embedded_payload,
    html_to_text,
    listing_id_in_url,
    matches_query,
    nightly_price,
    parse_detail,
    parse_money,
    parse_rating,
    parse_search_page,
    photo_variant,
    property_type_for,
)
from staylens.sources.base import SourceContext, listing_for_url

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "airbnb"
CURSOR_2 = "eyJzZWN0aW9uX29mZnNldCI6MCwiaXRlbXNfb2Zmc2V0IjoxOCwidmVyc2lvbiI6MX0="
CURSOR_3 = "eyJzZWN0aW9uX29mZnNldCI6MCwiaXRlbXNfb2Zmc2V0IjozNiwidmVyc2lvbiI6MX0="
CDN = "https://a0.muscache.com/im/pictures/hosting/Hosting-35561050/original"


def fixture_html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def search_payload(name: str = "search_p1.html") -> dict[str, Any]:
    return copy.deepcopy(embedded_payload(fixture_html(name), "StaysSearch"))


def detail_payload(name: str = "detail_35561050.html") -> dict[str, Any]:
    return copy.deepcopy(embedded_payload(fixture_html(name), "StaysPdpSections"))


def cards(payload: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = payload["data"]["presentation"]["staysSearch"]["results"][
        "searchResults"
    ]
    return found


def presentation(payload: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = payload["data"]["node"]["pdpPresentation"]
    return found


def search_listing() -> Listing:
    """The listing of the detail fixture as a search would have returned it."""
    return Listing(
        source="airbnb",
        source_id="35561050",
        url="https://www.airbnb.com/rooms/35561050",
        name="LUX | The Ocean Pearl Villa",
        city="Dubai",
        price_per_night=1929.0,
        currency="USD",
        review_score=8.6,
        review_count=98,
    )


# ---------------------------------------------------------------- search results


def test_search_page_maps_each_card_to_a_listing() -> None:
    page = parse_search_page(search_payload(), cursor=None, currency="USD")

    assert [item.source_id for item in page.listings] == [
        "1612832938807894374",
        "48163346",
        "1802936188789190102",
        "1034558134516121575",
    ]
    first = page.listings[0]
    assert first.source == "airbnb"
    assert first.url == "https://www.airbnb.com/rooms/1612832938807894374"
    assert first.name == "Villa on Beach with Private Pool The Palm Jumeirah"
    assert first.property_type == "villa"
    assert first.city == "Dubai"
    assert (first.lat, first.lng) == (25.1182, 55.1204)
    assert (first.review_score, first.review_count) == (9.66, 12)
    assert (first.price_per_night, first.currency) == (1814.0, "USD")
    assert first.detail_fetched is False
    assert first.emails == [] and first.phone is None and first.website is None


def test_search_photos_use_the_large_cdn_variant() -> None:
    first = parse_search_page(search_payload(), cursor=None, currency="USD").listings[0]

    assert len(first.photos) == 3
    photo = first.photos[0]
    assert photo.url == (
        "https://a0.muscache.com/im/pictures/prohost-api/Hosting-1612832938807894374/original/"
        "c1fd14b3-0852-4e0f-9c84-178d23febf3c.jpeg?im_w=1440"
    )
    assert (photo.width, photo.height) == (1440, 960)


def test_discounted_card_is_priced_at_what_the_guest_pays_per_night() -> None:
    by_id = {
        item.source_id: item
        for item in parse_search_page(search_payload(), cursor=None, currency="USD").listings
    }
    # "$3,213 for 2 nights, originally $4,224"
    assert by_id["48163346"].price_per_night == 1606.5


def test_listing_without_reviews_has_no_score() -> None:
    by_id = {
        item.source_id: item
        for item in parse_search_page(search_payload(), cursor=None, currency="USD").listings
    }
    new_listing = by_id["1802936188789190102"]  # rating label "New"
    assert new_listing.review_score is None
    assert new_listing.review_count is None


def test_property_type_follows_the_label_except_for_homes_named_villa() -> None:
    by_id = {
        item.source_id: item
        for item in parse_search_page(search_payload(), cursor=None, currency="USD").listings
    }
    # "Home in Dubai" named "Beautiful Villa with Pool, Jacuzzi, Barbecue"
    assert by_id["1802936188789190102"].property_type == "villa"
    # "Townhouse in Dubai"
    assert by_id["1034558134516121575"].property_type == "house"


@pytest.mark.parametrize(
    ("label", "name", "expected"),
    [
        ("Villa", "Sunset retreat", "villa"),
        ("Home", "Sunset retreat", "house"),
        ("Home", "Billionaire's Villa in Palm Jumeirah", "villa"),
        ("Apartment", "Sky Villa Residence", "apartment"),
        ("Place to stay", "Marina penthouse", "apartment"),
        (None, None, None),
    ],
)
def test_property_type_for(label: str | None, name: str | None, expected: str | None) -> None:
    assert property_type_for(label, name) == expected


def test_card_with_missing_optional_fields_still_yields_a_listing() -> None:
    payload = search_payload()
    card = cards(payload)[0]
    for key in ("structuredDisplayPrice", "avgRatingLocalized", "contextualPictures", "title"):
        del card[key]
    del card["demandStayListing"]["location"]

    listing = parse_search_page(payload, cursor=None, currency="USD").listings[0]

    assert listing.source_id == "1612832938807894374"
    assert listing.name == "Villa on Beach with Private Pool The Palm Jumeirah"
    assert listing.price_per_night is None and listing.currency is None
    assert listing.review_score is None
    assert listing.lat is None and listing.lng is None
    assert listing.photos == []


def test_card_that_is_not_a_listing_is_skipped() -> None:
    payload = search_payload()
    cards(payload).insert(1, {"__typename": "ExploreInsert", "title": "Explore nearby"})

    page = parse_search_page(payload, cursor=None, currency="USD")

    assert len(page.listings) == 4


def test_next_cursor_is_the_entry_after_the_requested_one() -> None:
    first = parse_search_page(search_payload("search_p1.html"), cursor=None, currency="USD")
    second = parse_search_page(search_payload("search_p2.html"), cursor=CURSOR_2, currency="USD")

    assert first.next_cursor == CURSOR_2
    assert second.next_cursor == CURSOR_3


def test_last_page_and_unknown_cursor_have_no_next_page() -> None:
    payload = search_payload("search_p2.html")
    cursors = payload["data"]["presentation"]["staysSearch"]["results"]["paginationInfo"][
        "pageCursors"
    ]

    assert parse_search_page(payload, cursor=cursors[-1], currency="USD").next_cursor is None
    assert parse_search_page(payload, cursor="bm90LW9mZmVyZWQ=", currency="USD").next_cursor is None


def test_search_payload_without_results_names_the_missing_container() -> None:
    payload = search_payload()
    del payload["data"]["presentation"]["staysSearch"]["results"]

    with pytest.raises(SourceError, match=r"data\.presentation\.staysSearch\.results"):
        parse_search_page(payload, cursor=None, currency="USD")


def test_search_payload_without_result_list_names_it() -> None:
    payload = search_payload()
    del payload["data"]["presentation"]["staysSearch"]["results"]["searchResults"]

    with pytest.raises(SourceError, match="searchResults"):
        parse_search_page(payload, cursor=None, currency="USD")


# ---------------------------------------------------------------- embedded state


def test_page_without_state_script_is_a_source_error() -> None:
    with pytest.raises(SourceError, match="data-deferred-state"):
        embedded_payload("<html><body><h1>Airbnb</h1></body></html>", "StaysSearch")


def test_state_without_the_operation_names_it() -> None:
    with pytest.raises(SourceError, match="StaysPdpSections"):
        embedded_payload(fixture_html("search_p1.html"), "StaysPdpSections")


def test_broken_state_json_is_a_source_error() -> None:
    page = (
        '<script id="data-deferred-state-0" type="application/json">{"niobeClientData": [</script>'
    )
    with pytest.raises(SourceError, match="not valid JSON"):
        embedded_payload(page, "StaysSearch")


# ---------------------------------------------------------------- small parsers


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("$3,628", 3628.0),
        ("$1,813.75", 1813.75),
        ("1.813,75 €", 1813.75),
        ("Rp61,234,567", 61234567.0),
        ("€ 950", 950.0),
        ("3 628 $", 3628.0),
        ("$12.5", 12.5),
        ("Free", None),
        (None, None),
    ],
)
def test_parse_money(text: str | None, expected: float | None) -> None:
    assert parse_money(text) == expected


def test_nightly_price_divides_the_stay_price_by_its_nights() -> None:
    assert nightly_price({"primaryLine": {"price": "$1,000", "qualifier": "for 5 nights"}}) == 200.0
    assert nightly_price({"primaryLine": {"price": "$333", "qualifier": "for 1 night"}}) == 333.0


def test_nightly_price_is_unknown_when_the_qualifier_names_no_night_count() -> None:
    assert nightly_price({"primaryLine": {"price": "$4,500", "qualifier": "monthly"}}) is None
    assert nightly_price({"primaryLine": {"price": "$4,500"}}) is None
    assert nightly_price(None) is None


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("4.83 (12)", (9.66, 12)),
        ("5.0 (1,234)", (10.0, 1234)),
        ("4,5 (7)", (9.0, 7)),
        ("New", (None, None)),
        (None, (None, None)),
    ],
)
def test_parse_rating(label: str | None, expected: tuple[float | None, int | None]) -> None:
    assert parse_rating(label) == expected


@pytest.mark.parametrize(
    ("node_id", "expected"),
    [
        ("RGVtYW5kU3RheUxpc3Rpbmc6MzU1NjEwNTA=", "35561050"),
        ("35561050", "35561050"),
        (1612832938807894374, "1612832938807894374"),
        ("not base64 at all", None),
        ("aGVsbG8=", None),  # decodes, but to no numeric id
        (None, None),
    ],
)
def test_decode_listing_id(node_id: object, expected: str | None) -> None:
    assert decode_listing_id(node_id) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.airbnb.co.id/rooms/48024346?source_impression_id=p3_1794671409", "48024346"),
        ("https://airbnb.com/rooms/35561050", "35561050"),
        ("https://fr.airbnb.ca/rooms/35561050/", "35561050"),
        ("https://www.airbnb.com.au/rooms/plus/35561050?adults=2", "35561050"),
        ("https://WWW.AIRBNB.CO.UK/rooms/35561050/photos", "35561050"),
        (" http://www.airbnb.com/rooms/1612832938807894374 ", "1612832938807894374"),
        ("https://www.airbnb.com/rooms/abc", None),
        ("https://www.airbnb.com/experiences/35561050", None),
        ("https://www.airbnb.com/rooms/35561050abc", None),
        ("https://evil-airbnb.com/rooms/35561050", None),
        ("https://www.airbnb.com.example.net/rooms/35561050", None),
        ("https://airbnb.evil.example/rooms/35561050", None),
        ("ftp://www.airbnb.com/rooms/35561050", None),
        ("https://www.agoda.com/villa-kayu/hotel/bali-id.html", None),
    ],
)
def test_listing_id_in_url(url: str, expected: str | None) -> None:
    assert listing_id_in_url(url) == expected


def test_a_room_address_becomes_a_listing_on_the_canonical_page() -> None:
    listing = listing_for_url("https://www.airbnb.co.id/rooms/48024346?source_impression_id=p3")

    assert listing is not None
    assert (listing.lead_id, listing.url) == (
        "airbnb:48024346",
        "https://www.airbnb.com/rooms/48024346",
    )
    assert listing.detail_fetched is False
    assert listing_for_url("https://www.booking.com/hotel/id/villa-kayu.html") is None


@pytest.mark.parametrize(
    ("original_width", "expected_width"),
    [
        (600, 720),  # smaller than every variant: the smallest one
        (735, 720),
        (1260, 1200),
        (1350, 1440),  # 6.7% upscaling is accepted
        (1920, 1920),
        (2048, 1920),
        (2327, 1920),  # 2560 would be just over 10% upscaling
        (2328, 2560),
        (2559, 2560),
        (6000, 2560),
        (None, 1440),
    ],
)
def test_photo_variant_is_the_largest_the_original_fills(
    original_width: int | None, expected_width: int
) -> None:
    url, width = photo_variant(f"{CDN}/a.jpeg?aki_policy=large", original_width, 1440)

    assert width == expected_width
    assert url == f"{CDN}/a.jpeg?im_w={expected_width}"


def test_photo_variant_leaves_foreign_urls_alone() -> None:
    url = "https://example.com/photos/a.jpg?size=big"
    assert photo_variant(url, 3000, 1440) == (url, None)


def test_html_to_text_keeps_line_breaks_and_drops_tags() -> None:
    markup = "Sea &amp; sky.<br /><br /><b>The space</b><br />Four bedrooms,  one pool."
    assert html_to_text(markup) == "Sea & sky.\n\nThe space\nFour bedrooms, one pool."


# ---------------------------------------------------------------- search URL


def url_params(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def test_search_url_defaults_to_a_stay_thirty_days_out() -> None:
    query = SearchQuery(location="Palm Jumeirah, Dubai", nights=3, adults=4, currency="eur")

    url = build_search_url(query, today=date(2026, 11, 14))

    assert url.startswith("https://www.airbnb.com/s/Palm-Jumeirah--Dubai/homes?")
    params = url_params(url)
    assert params["query"] == ["Palm Jumeirah, Dubai"]
    assert params["checkin"] == ["2026-12-14"]
    assert params["checkout"] == ["2026-12-17"]
    assert params["adults"] == ["4"]
    assert params["currency"] == ["EUR"]
    assert params["locale"] == ["en"]
    assert "cursor" not in params and "price_min" not in params
    assert "l2_property_type_ids[]" not in params and "room_types[]" not in params


def test_search_url_uses_the_requested_checkin_and_cursor() -> None:
    query = SearchQuery(location="Ubud", checkin=date(2027, 2, 1), nights=2)

    params = url_params(build_search_url(query, today=date(2026, 11, 14), cursor=CURSOR_2))

    assert params["checkin"] == ["2027-02-01"]
    assert params["checkout"] == ["2027-02-03"]
    assert params["cursor"] == [CURSOR_2]


def test_villa_keyword_selects_entire_houses() -> None:
    query = SearchQuery(location="Palm Jumeirah, Dubai", keywords="luxury villa")

    params = url_params(build_search_url(query, today=date(2026, 11, 14)))

    assert params["l2_property_type_ids[]"] == ["1"]
    assert params["room_types[]"] == ["Entire home/apt"]


def test_property_types_map_to_the_site_filter() -> None:
    homes = SearchQuery(location="Bali", property_types=["apartment", "villa", "house"])
    hotels = SearchQuery(location="Bali", property_types=["hotel", "apartment"])
    unmapped = SearchQuery(location="Bali", property_types=["villa", "other"])

    home_params = url_params(build_search_url(homes, today=date(2026, 11, 14)))
    hotel_params = url_params(build_search_url(hotels, today=date(2026, 11, 14)))
    unmapped_params = url_params(build_search_url(unmapped, today=date(2026, 11, 14)))

    assert home_params["l2_property_type_ids[]"] == ["1", "3"]
    assert home_params["room_types[]"] == ["Entire home/apt"]
    assert hotel_params["l2_property_type_ids[]"] == ["3", "4"]
    assert "room_types[]" not in hotel_params
    assert "l2_property_type_ids[]" not in unmapped_params


def test_property_types_take_precedence_over_keyword_types() -> None:
    query = SearchQuery(location="Bali", property_types=["apartment"], keywords="villa")

    params = url_params(build_search_url(query, today=date(2026, 11, 14)))

    assert params["l2_property_type_ids[]"] == ["3"]


def test_min_price_is_sent_as_the_trip_total() -> None:
    query = SearchQuery(location="Bali", nights=3, min_price=250.5)

    params = url_params(build_search_url(query, today=date(2026, 11, 14)))

    assert params["price_min"] == ["751"]
    assert params["price_filter_num_nights"] == ["3"]
    assert params["price_filter_input_type"] == ["2"]


def test_matches_query_enforces_types_and_minimum_price() -> None:
    villa = search_listing().model_copy(update={"property_type": "villa", "price_per_night": 500.0})
    unpriced = villa.model_copy(update={"price_per_night": None})

    assert matches_query(villa, SearchQuery(location="x"))
    assert matches_query(villa, SearchQuery(location="x", property_types=["villa", "house"]))
    assert not matches_query(villa, SearchQuery(location="x", property_types=["apartment"]))
    assert matches_query(villa, SearchQuery(location="x", min_price=500))
    assert not matches_query(villa, SearchQuery(location="x", min_price=500.01))
    assert not matches_query(unpriced, SearchQuery(location="x", min_price=100))
    assert matches_query(unpriced, SearchQuery(location="x"))


def test_type_words_in_keywords_restrict_the_search_like_property_types() -> None:
    villa = search_listing().model_copy(update={"property_type": "villa"})
    house = search_listing().model_copy(update={"property_type": "house"})

    assert matches_query(villa, SearchQuery(location="x", keywords="Luxury Villas"))
    assert not matches_query(house, SearchQuery(location="x", keywords="Luxury Villas"))
    # Words that merely contain a type name are not type words.
    assert matches_query(house, SearchQuery(location="x", keywords="beachfront hotelier"))
    # Explicit property types win over the keywords.
    assert matches_query(
        house, SearchQuery(location="x", keywords="villa", property_types=["house"])
    )


# ---------------------------------------------------------------- listing page


def test_detail_fills_the_listing_from_the_page() -> None:
    before = search_listing()

    listing = parse_detail(detail_payload(), before)

    assert listing.detail_fetched is True
    assert listing.name == "LUX | The Ocean Pearl Villa"
    assert listing.property_type == "villa"
    assert listing.host_name == "Abbas Hassan"
    assert (listing.city, listing.region, listing.country_code) == ("Dubai", "Dubai", "AE")
    assert (listing.lat, listing.lng) == (25.1294, 55.1347)
    assert (listing.review_score, listing.review_count) == (8.74, 100)
    # The page was opened without dates: the price of the search is kept.
    assert (listing.price_per_night, listing.currency) == (1929.0, "USD")
    assert listing.emails == [] and listing.phone is None and listing.website is None
    assert before.detail_fetched is False


def test_detail_description_is_plain_text() -> None:
    listing = parse_detail(detail_payload(), search_listing())

    assert listing.description is not None
    assert listing.description.startswith("Welcome to The Ocean Pearl Villa! This villa is one")
    assert "\n\nThe space\nThe Villa has 4 double bedrooms" in listing.description
    assert "<" not in listing.description


def test_detail_amenities_leave_out_what_the_place_lacks() -> None:
    listing = parse_detail(detail_payload(), search_listing())

    assert listing.amenities[:3] == ["Bay view", "Beach view", "City skyline view"]
    assert "Bathtub" in listing.amenities
    assert "Free washer – In unit" in listing.amenities
    # Listed under "Not included" with available: false
    assert "Heating" not in listing.amenities
    assert len(listing.amenities) == len(set(listing.amenities)) == 26


def test_detail_photos_follow_the_display_order_with_tour_rooms() -> None:
    photos = parse_detail(detail_payload(), search_listing()).photos

    assert len(photos) == 12
    assert len({photo.url for photo in photos}) == 12
    cover = photos[0]
    assert cover.url == f"{CDN}/0658e015-b828-4373-af1e-f19c27fdaadc.jpeg?im_w=2560"
    assert (cover.caption, cover.room) == ("Patio", "exterior")
    assert (cover.width, cover.height) == (2560, 1707)
    assert [photo.room for photo in photos[:5]] == [
        "exterior",  # tour stop "Patio"
        "garden",  # tour stop "Backyard", captioned "Private Pool"
        "exterior",
        "dining",
        "living",
    ]


def test_detail_photo_without_caption_is_captioned_with_its_room() -> None:
    photos = parse_detail(detail_payload(), search_listing()).photos

    dining = photos[3]
    assert dining.url == f"{CDN}/fbf1f8f3-e374-4f99-bf1b-e0397f70d15f.jpeg?im_w=2560"
    assert (dining.caption, dining.room) == ("Dining area", "dining")


def test_detail_photo_from_the_catch_all_stop_keeps_only_its_own_caption() -> None:
    photos = parse_detail(detail_payload(), search_listing()).photos

    extra = photos[5]  # filed under "Additional photos"
    assert extra.caption == "Award Winning Super Host! Airbnb 2024 Professional Host Summit!"
    assert extra.room is None


def test_detail_photo_variant_depends_on_the_original_width() -> None:
    photos = parse_detail(detail_payload(), search_listing()).photos

    smaller = photos[8]  # original is 1920 x 1280
    assert smaller.url == f"{CDN}/96196f5c-0638-42e8-877d-edb534a1e894.jpeg?im_w=1920"
    assert (smaller.width, smaller.height) == (1920, 1280)


def test_detail_without_hero_media_uses_the_photo_tour() -> None:
    payload = detail_payload()
    del presentation(payload)["heroMedia"]

    photos = parse_detail(payload, search_listing()).photos

    assert len(photos) == 12
    assert (photos[0].caption, photos[0].room) == ("Living room", "living")


def test_detail_with_missing_optional_sections_keeps_search_values() -> None:
    payload = detail_payload()
    for key in (
        "hostInfo",
        "descriptions",
        "amenities",
        "heroMedia",
        "mediaTour",
        "location",
        "quality",
        "title",
        "localizedLocation",
        "seoLinks",
    ):
        del presentation(payload)[key]
    del payload["data"]["node"]["location"]
    before = search_listing().model_copy(update={"lat": 25.1, "lng": 55.1})

    listing = parse_detail(payload, before)

    assert listing.detail_fetched is True
    assert listing.name == before.name
    assert listing.host_name is None
    assert listing.description is None
    assert listing.amenities == [] and listing.photos == []
    assert (listing.city, listing.country_code) == ("Dubai", None)
    assert (listing.lat, listing.lng) == (25.1, 55.1)
    assert (listing.review_score, listing.review_count) == (8.6, 98)


def test_detail_reads_city_region_and_country_from_a_three_part_heading() -> None:
    payload = detail_payload()
    location = presentation(payload)["location"]
    for detail in (*location["seeAllLocationDetails"], *location["previewLocationDetails"]):
        if detail["id"] == "neighborhood":
            detail["title"] = "Malibu, California, United States"

    listing = parse_detail(payload, search_listing())

    # The fixture's breadcrumbs name another country, so they add nothing here.
    assert (listing.city, listing.region, listing.country_code) == ("Malibu", "California", "US")


def test_detail_of_a_listing_without_neighbourhood_text() -> None:
    """This capture heads its location section with a subtitle instead, was filed by the host
    as a plain home and shows portrait photos."""
    before = Listing(
        source="airbnb",
        source_id="1588988717844654501",
        url="https://www.airbnb.com/rooms/1588988717844654501",
        name="AlifStudio| w. Freeparking| 10 min to Burj Khalifa",
    )

    listing = parse_detail(detail_payload("detail_1588988717844654501.html"), before)

    assert (listing.city, listing.region, listing.country_code) == ("Dubai", "Dubai", "AE")
    assert listing.property_type == "house"
    assert listing.host_name == "Shahzin"
    assert (listing.review_score, listing.review_count) == (9.76, 41)
    assert listing.description is not None
    assert listing.description.startswith("ALIF - THIS IS A COMPLETELY PRIVATE ROOM\nNOTHING")
    assert len(listing.photos) == 10
    portrait = listing.photos[2]  # original is 3024 x 3641
    assert portrait.url.endswith("/6a9adbfa-4cde-4c52-a85b-db1447a370ae.jpeg?im_w=2560")
    assert (portrait.width, portrait.height) == (2560, 3082)
    uncaptioned = listing.photos[4]  # in "Additional photos", no caption of its own
    assert uncaptioned.caption is None and uncaptioned.room is None
    assert [photo.room for photo in listing.photos[7:]] == ["kitchen", "kitchen", "bathroom"]


def test_detail_takes_the_country_from_the_breadcrumbs_when_there_is_no_heading() -> None:
    payload = detail_payload("detail_1588988717844654501.html")
    presentation(payload)["location"]["subtitle"] = None

    listing = parse_detail(payload, search_listing())

    assert (listing.city, listing.region, listing.country_code) == ("Dubai", "Dubai", "AE")


def test_detail_of_a_listing_without_a_photo_tour() -> None:
    """This host never arranged rooms (one unnamed tour stop) and left the camera's file
    names ("NAS00335-HDR") as captions; the originals are 1350 px wide."""
    before = Listing(
        source="airbnb",
        source_id="1663532468070911988",
        url="https://www.airbnb.com/rooms/1663532468070911988",
        name="Elegant 3BR Family Villa | Private Garden",
    )

    listing = parse_detail(detail_payload("detail_1663532468070911988.html"), before)

    assert listing.host_name == "Citi Home"
    assert listing.property_type == "villa"
    assert len(listing.photos) == 6
    assert all(photo.caption is None and photo.room is None for photo in listing.photos)
    assert listing.photos[0].url == (
        "https://a0.muscache.com/im/pictures/hosting/Hosting-1663532468070911988/original/"
        "d37602f6-2003-4166-9ab9-3373c2f8aabc.jpeg?im_w=1440"
    )
    assert (listing.photos[0].width, listing.photos[0].height) == (1440, 960)


@pytest.mark.parametrize(
    ("written", "kept"),
    [
        ("IMG_2041", None),
        ("DSC01234.JPG", None),
        ("NAS00152-HDR-2", None),
        ("Bedroom 2", "Bedroom 2"),
        ("Suite 101 terrace", "Suite 101 terrace"),
    ],
)
def test_camera_file_names_are_not_captions(written: str, kept: str | None) -> None:
    payload = detail_payload("detail_1663532468070911988.html")
    image = presentation(payload)["heroMedia"]["edges"][0]["node"]["image"]
    for key in ("localizedStringWithTranslationPreference", "localizedString", "source"):
        image["caption"]["user"][key] = written

    assert parse_detail(payload, search_listing()).photos[0].caption == kept


def test_detail_payload_without_presentation_names_the_missing_container() -> None:
    payload = detail_payload()
    payload["data"]["node"] = None

    with pytest.raises(SourceError, match=r"data\.node\.pdpPresentation.*rooms/35561050"):
        parse_detail(payload, search_listing())


# ---------------------------------------------------------------- driving the browser


class FakePage:
    def __init__(self) -> None:
        self.html = ""
        self.closed = False

    def content(self) -> str:
        return self.html

    def wait_for_timeout(self, _ms: float) -> None:
        return None

    def close(self) -> None:
        self.closed = True


@dataclass
class FakeCapture:
    items: list[CapturedResponse] = field(default_factory=list)


class FakeBrowser:
    """Serves ``respond(url)`` as page HTML; ``api(url)`` are the API responses captured
    while that page loads."""

    def __init__(
        self,
        respond: Callable[[str], str],
        api: Callable[[str], list[CapturedResponse]] | None = None,
    ) -> None:
        self.respond = respond
        self.api = api
        self.urls: list[str] = []
        self.pages: list[FakePage] = []
        self._capture: FakeCapture | None = None

    def new_page(self) -> FakePage:
        self.pages.append(FakePage())
        return self.pages[-1]

    def goto(self, page: FakePage, url: str) -> None:
        self.urls.append(url)
        page.html = self.respond(url)
        if self.api is not None and self._capture is not None:
            self._capture.items.extend(self.api(url))

    @contextmanager
    def capture_json(self, _page: FakePage, _match: str) -> Iterator[FakeCapture]:
        self._capture = FakeCapture()
        try:
            yield self._capture
        finally:
            self._capture = None


def context(browser: FakeBrowser, raw_dir: Path) -> SourceContext:
    return SourceContext(
        cfg=AppConfig(),
        browser=cast(BrowserSession, browser),
        http=cast(HttpFetcher, None),
        raw_dir=raw_dir,
    )


def serve_search_pages(url: str) -> str:
    """Page 1 without a cursor, page 2 for every cursor (so later cursors repeat it)."""
    return fixture_html("search_p2.html" if "cursor" in url_params(url) else "search_p1.html")


def test_search_pages_on_with_the_site_cursor_until_the_limit(tmp_path: Path) -> None:
    browser = FakeBrowser(serve_search_pages)
    query = SearchQuery(location="Palm Jumeirah, Dubai", limit=5)

    listings = AirbnbSource().search(query, context(browser, tmp_path))

    assert [item.source_id for item in listings] == [
        "1612832938807894374",
        "48163346",
        "1802936188789190102",
        "1034558134516121575",
        "1794184071521203112",
    ]
    assert len(browser.urls) == 2
    assert "cursor" not in url_params(browser.urls[0])
    assert url_params(browser.urls[1])["cursor"] == [CURSOR_2]
    assert all(page.closed for page in browser.pages)
    assert len(list(tmp_path.iterdir())) == 2  # one raw payload per result page


def test_search_for_villas_keeps_paging_past_other_homes(tmp_path: Path) -> None:
    browser = FakeBrowser(serve_search_pages)
    query = SearchQuery(location="Palm Jumeirah, Dubai", keywords="villa", limit=4)

    listings = AirbnbSource().search(query, context(browser, tmp_path))

    # Page 1 holds three villas and a townhouse, page 2 one villa and a home.
    assert [item.source_id for item in listings] == [
        "1612832938807894374",
        "48163346",
        "1802936188789190102",
        "1794184071521203112",
    ]
    assert len(browser.urls) == 2


def test_search_stops_at_the_limit_without_loading_another_page(tmp_path: Path) -> None:
    browser = FakeBrowser(serve_search_pages)

    listings = AirbnbSource().search(
        SearchQuery(location="Palm Jumeirah, Dubai", limit=3), context(browser, tmp_path)
    )

    assert len(listings) == 3
    assert len(browser.urls) == 1


def test_search_stops_when_a_page_brings_nothing_new(tmp_path: Path) -> None:
    browser = FakeBrowser(serve_search_pages)

    listings = AirbnbSource().search(
        SearchQuery(location="Palm Jumeirah, Dubai", limit=40), context(browser, tmp_path)
    )

    assert len(listings) == 6
    assert len({item.source_id for item in listings}) == 6
    assert len(browser.urls) == 3  # the third page repeated the second


def test_search_enforces_requested_types_and_minimum_price(tmp_path: Path) -> None:
    browser = FakeBrowser(serve_search_pages)
    query = SearchQuery(
        location="Palm Jumeirah, Dubai", property_types=["villa"], min_price=1000, limit=40
    )

    listings = AirbnbSource().search(query, context(browser, tmp_path))

    # Left out: a villa at 634 a night, and the two houses.
    assert [item.source_id for item in listings] == [
        "1612832938807894374",
        "48163346",
        "1794184071521203112",
    ]


def test_search_falls_back_to_the_api_response_the_page_requested(tmp_path: Path) -> None:
    payload = search_payload("search_p2.html")
    del payload["data"]["presentation"]["staysSearch"]["results"]["paginationInfo"]
    response = CapturedResponse(
        url="https://www.airbnb.com/api/v3/StaysSearch/abc?operationName=StaysSearch",
        status=200,
        data={"data": payload["data"]},
        post_data=None,
    )
    browser = FakeBrowser(lambda _url: "<html><body></body></html>", lambda _url: [response])

    listings = AirbnbSource().search(
        SearchQuery(location="Palm Jumeirah, Dubai"), context(browser, tmp_path)
    )

    assert [item.source_id for item in listings] == ["1794184071521203112", "1537583441738198684"]


def test_search_page_without_any_payload_is_a_source_error(tmp_path: Path) -> None:
    browser = FakeBrowser(lambda _url: "<html><body><h1>Airbnb</h1></body></html>")

    with pytest.raises(SourceError, match=r"StaysSearch.*data-deferred-state"):
        AirbnbSource().search(SearchQuery(location="Nowhere"), context(browser, tmp_path))
    assert all(page.closed for page in browser.pages)


def test_detail_opens_the_listing_url_and_saves_the_payload_once(tmp_path: Path) -> None:
    browser = FakeBrowser(lambda _url: fixture_html("detail_35561050.html"))

    listing = AirbnbSource().detail(search_listing(), context(browser, tmp_path))

    assert browser.urls == ["https://www.airbnb.com/rooms/35561050"]
    assert listing.detail_fetched is True
    assert len(listing.photos) == 12
    saved = list(tmp_path.iterdir())
    assert len(saved) == 1
    assert (
        json.loads(saved[0].read_text(encoding="utf-8"))["data"]["node"]["propertyType"] == "VILLA"
    )
