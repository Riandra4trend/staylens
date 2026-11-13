"""Booking.com adapter: parsers against trimmed real captures (Mykonos, December 2026)."""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path
from typing import Any, get_args
from urllib.parse import parse_qs, urlsplit

import pytest

from staylens.errors import SourceError
from staylens.schemas.leads import Listing, PropertyType, SearchQuery
from staylens.sources.booking import (
    ACCOMMODATION_TYPES,
    SearchCollector,
    applied_type_ids,
    build_search_url,
    clean_caption,
    extract_apollo_state,
    extract_search_payload,
    largest_photo_url,
    matches_query,
    parse_property_page,
    parse_search_payload,
    property_description,
    property_type_for,
    search_payload_from_graphql,
    search_total,
    type_filter_ids,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "booking"
PHOTO_KEY = "ad8915903f109be94be9f5e103bd4c2bf0823d79ff0bc33e29c14e75bb238a47"
THALIA_PHOTO = (
    f"https://cf.bstatic.com/xdata/images/hotel/max1280x900/700551536.jpg?k={PHOTO_KEY}&o="
)


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def page_payload() -> dict[str, Any]:
    """Server-rendered batch: SeaCode Villas, Mykonos Dream Villas, Villa Joy, Thalia Luxe."""
    return copy.deepcopy(extract_search_payload(fixture_text("search_mykonos_villas.html")))


def graphql_payload() -> dict[str, Any]:
    """GraphQL batch (offset 25): Villa Paschalia, Elia Sea View, Vasiliki's Sea View Villa."""
    response = json.loads(fixture_text("fullsearch_offset25.json"))
    payload = search_payload_from_graphql(response)
    assert payload is not None
    return payload


def by_id(listings: list[Listing]) -> dict[str, Listing]:
    return {listing.source_id: listing for listing in listings}


def search_listing(source_id: str) -> Listing:
    listings = parse_search_payload(page_payload(), nights=2) + parse_search_payload(
        graphql_payload(), nights=2
    )
    return by_id(listings)[source_id]


def state_page(state: dict[str, Any]) -> str:
    script = f'<script type="application/json" data-capla-store-data="apollo">{json.dumps(state)}'
    return f"<html><body>{script}</script></body></html>"


# ---------------------------------------------------------------- search URL


def test_search_url_carries_dates_guests_currency_and_language() -> None:
    query = SearchQuery(location="Mykonos", nights=3, adults=4, currency="eur")
    url = build_search_url(query, date(2026, 11, 14))
    params = parse_qs(urlsplit(url).query)

    assert url.startswith("https://www.booking.com/searchresults.html?")
    assert params["ss"] == ["Mykonos"]
    assert params["checkin"] == ["2026-12-14"]  # today + 30 days
    assert params["checkout"] == ["2026-12-17"]
    assert params["group_adults"] == ["4"]
    assert params["selected_currency"] == ["EUR"]
    assert params["lang"] == ["en-us"]
    assert "nflt" not in params


def test_search_url_uses_the_given_checkin_and_language() -> None:
    query = SearchQuery(location="Ubud, Bali", checkin=date(2027, 2, 1), nights=1, language="de")
    params = parse_qs(urlsplit(build_search_url(query, date(2026, 11, 14))).query)

    assert params["ss"] == ["Ubud, Bali"]
    assert (params["checkin"], params["checkout"]) == (["2027-02-01"], ["2027-02-02"])
    assert params["lang"] == ["de"]


def test_search_url_filters_by_property_type() -> None:
    today = date(2026, 11, 14)
    villas = SearchQuery(location="Mykonos", property_types=["villa"])
    mixed = SearchQuery(location="Mykonos", property_types=["villa", "resort"])

    assert parse_qs(urlsplit(build_search_url(villas, today)).query)["nflt"] == ["ht_id=213"]
    assert parse_qs(urlsplit(build_search_url(mixed, today)).query)["nflt"] == [
        "ht_id=206;ht_id=212;ht_id=213"
    ]


# ---------------------------------------------------------------- property types


def test_accommodation_type_ids_map_to_our_types() -> None:
    assert property_type_for(213) == "villa"
    assert property_type_for(201) == "apartment"
    assert property_type_for(219) == "apartment"  # condo hotel
    assert property_type_for(204) == "hotel"
    assert property_type_for(220) == "house"  # vacation home
    assert property_type_for(216) == "guesthouse"
    assert property_type_for(203) == "hostel"
    assert property_type_for(212) == "resort"  # "Resort Villages" contains "villa"
    assert property_type_for(215) == "other"  # boats: a Booking type we have no name for


def test_unknown_accommodation_type_is_none() -> None:
    assert property_type_for(999) is None
    assert property_type_for(None) is None
    assert property_type_for("213") is None


def test_every_property_type_has_a_site_filter() -> None:
    for kind in get_args(PropertyType):
        ids = type_filter_ids([kind])
        assert ids, kind
        assert all(property_type_for(tid) == kind for tid in ids)
    assert type_filter_ids([]) == []
    assert set(type_filter_ids(get_args(PropertyType))) == set(ACCOMMODATION_TYPES)


# ---------------------------------------------------------------- photos and captions


def test_photo_urls_are_rewritten_to_the_largest_size() -> None:
    relative = f"/xdata/images/hotel/square600/700551536.jpg?k={PHOTO_KEY}&o="
    absolute = f"https://cf.bstatic.com/xdata/images/hotel/max300/700551536.jpg?k={PHOTO_KEY}&o="

    assert largest_photo_url(relative) == THALIA_PHOTO
    assert largest_photo_url(absolute) == THALIA_PHOTO
    assert largest_photo_url(THALIA_PHOTO) == THALIA_PHOTO


def test_caption_drops_the_property_and_city_tail() -> None:
    name = "Thalia Luxe 4-Bedroom Pool Villa"
    alt = "a bathroom with a sink and a mirror at Thalia Luxe 4-Bedroom Pool Villa in Mikonos"

    assert clean_caption(alt, name) == "a bathroom with a sink and a mirror"
    assert (
        clean_caption("a white bedroom with a large bed", name)
        == "a white bedroom with a large bed"
    )
    assert clean_caption(f"{name} in Mikonos", name) is None
    assert clean_caption(None, name) is None
    assert clean_caption("  ", name) is None


# ---------------------------------------------------------------- search payloads


def test_search_payload_is_read_from_the_embedded_state() -> None:
    payload = page_payload()

    assert search_total(payload) == 41
    assert applied_type_ids(payload) == {213}
    assert [row["basicPropertyData"]["id"] for row in payload["results"]] == [
        4774475,
        293000,
        9560061,
        14367401,
    ]


def test_page_without_state_names_the_missing_container() -> None:
    with pytest.raises(SourceError, match="Apollo state"):
        extract_apollo_state("<html><body><h1>Booking.com</h1></body></html>")


def test_state_that_is_not_json_is_a_source_error() -> None:
    html = '<script type="application/json" data-capla-store-data="apollo">{"ROOT_QUERY": </script>'
    with pytest.raises(SourceError, match="not valid JSON"):
        extract_apollo_state(html)


def test_state_without_a_search_names_the_missing_entry() -> None:
    html = state_page({"ROOT_QUERY": {"searchQueries": {"__typename": "SearchQueries"}}})
    with pytest.raises(SourceError, match=r"searchQueries\.search"):
        extract_search_payload(html)


def test_search_listing_values() -> None:
    listing = by_id(parse_search_payload(page_payload(), nights=2))["4774475"]

    assert listing.source == "booking"
    assert listing.lead_id == "booking:4774475"
    assert listing.url == "https://www.booking.com/hotel/gr/seacode-villa.html"
    assert listing.name == "SeaCode Villas"
    assert listing.property_type == "villa"
    assert listing.address == "Μυκόνου Platys Gialos, Paraga"
    assert listing.city == "Μύκονος"
    assert listing.country_code == "GR"
    assert listing.lat == pytest.approx(37.413142797314)
    assert listing.lng == pytest.approx(25.347438914043)
    assert listing.star_rating == 4.0
    assert listing.review_score == 9.6
    assert listing.review_count == 114
    assert listing.price_per_night == 170.42  # US$340.85 for the two nights
    assert listing.currency == "USD"
    assert [photo.url for photo in listing.photos] == [
        "https://cf.bstatic.com/xdata/images/hotel/max1280x900/384971587.jpg"
        "?k=428a73474cc70d4423e6cb8ad96f99cd53cf3f019af661fe9f16883e30675020&o="
    ]
    assert listing.detail_fetched is False
    assert listing.description is None
    assert listing.amenities == []


def test_price_is_the_stay_total_divided_by_the_nights() -> None:
    payload = page_payload()

    two = by_id(parse_search_payload(payload, nights=2))["293000"]
    five = by_id(parse_search_payload(payload, nights=5))["293000"]

    assert two.price_per_night == 217.5  # US$435 for the stay
    assert five.price_per_night == 87.0


def test_property_without_reviews_or_rating_has_none_not_zero() -> None:
    # Booking sends score 0 / count 0 and no starRating object for Villa Joy.
    listing = by_id(parse_search_payload(page_payload(), nights=2))["9560061"]

    assert listing.name == "Villa Joy"
    assert listing.review_score is None
    assert listing.review_count is None
    assert listing.star_rating is None
    assert listing.price_per_night == 422.19


def test_a_hotel_selling_villas_keeps_its_own_type() -> None:
    listing = by_id(parse_search_payload(page_payload(), nights=2))["293000"]

    assert listing.name == "Mykonos Dream Villas"
    assert listing.property_type == "hotel"


def test_graphql_batch_parses_like_the_embedded_state() -> None:
    # GraphQL responses name the review fields reviewScore.score / reviewCount.
    listings = by_id(parse_search_payload(graphql_payload(), nights=2))

    assert list(listings) == ["8509591", "2637668", "14210788"]
    vasiliki = listings["14210788"]
    assert vasiliki.name == "Vasiliki's Sea View Villa Mykonos By SEM"
    assert vasiliki.url == "https://www.booking.com/hotel/gr/vasilikis-sea-view-villa-mykonos.html"
    assert (vasiliki.review_score, vasiliki.review_count) == (6.1, 8)
    assert vasiliki.star_rating == 3.0
    assert vasiliki.price_per_night == 309.75
    assert vasiliki.photos[0].url.startswith(
        "https://cf.bstatic.com/xdata/images/hotel/max1280x900/700065745.jpg?k="
    )
    assert (listings["2637668"].review_score, listings["2637668"].review_count) == (9.5, 4)
    assert listings["2637668"].star_rating is None
    assert listings["8509591"].review_score is None
    assert listings["8509591"].price_per_night == 2827.0


def test_other_graphql_operations_are_not_search_batches() -> None:
    assert search_payload_from_graphql({"data": {"wishlistService": {"lists": []}}}) is None
    assert search_payload_from_graphql({"errors": [{"message": "bad"}]}) is None
    assert search_payload_from_graphql(None) is None


def test_missing_optional_fields_do_not_fail_the_batch() -> None:
    payload = page_payload()
    row = payload["results"][0]
    basic = row["basicPropertyData"]
    for key in ("photos", "starRating", "reviews", "accommodationTypeId"):
        del basic[key]
    for key in ("address", "city", "latitude", "longitude"):
        del basic["location"][key]
    del row["priceDisplayInfoIrene"]
    del row["blocks"]

    listings = parse_search_payload(payload, nights=2)

    assert len(listings) == 4
    bare = listings[0]
    assert (bare.source_id, bare.name) == ("4774475", "SeaCode Villas")
    assert bare.url == "https://www.booking.com/hotel/gr/seacode-villa.html"
    assert bare.photos == []
    assert bare.price_per_night is None
    assert bare.currency is None
    assert bare.property_type is None
    assert (bare.lat, bare.lng, bare.address, bare.city) == (None, None, None, None)
    assert bare.country_code == "GR"


def test_price_falls_back_to_the_offered_block() -> None:
    payload = page_payload()
    del payload["results"][1]["priceDisplayInfoIrene"]

    listing = by_id(parse_search_payload(payload, nights=2))["293000"]

    assert (listing.price_per_night, listing.currency) == (217.5, "USD")


def test_payload_without_results_names_the_missing_list() -> None:
    with pytest.raises(SourceError, match="'results'"):
        parse_search_payload({"pagination": {"nbResultsTotal": 3}}, nights=2)


def test_results_without_property_data_are_a_source_error() -> None:
    with pytest.raises(SourceError, match="basicPropertyData"):
        parse_search_payload({"results": [{"displayName": {"text": "A"}}]}, nights=2)


def test_empty_result_list_is_no_listings() -> None:
    assert parse_search_payload({"results": []}, nights=2) == []


def test_result_without_identity_names_the_missing_fields() -> None:
    payload = page_payload()
    del payload["results"][2]["basicPropertyData"]["pageName"]
    del payload["results"][2]["displayName"]

    with pytest.raises(SourceError, match=r"basicPropertyData\.pageName, displayName\.text"):
        parse_search_payload(payload, nights=2)


# ---------------------------------------------------------------- collecting batches


def test_collector_asks_for_more_until_the_search_is_exhausted() -> None:
    collector = SearchCollector(SearchQuery(location="Mykonos", limit=40))
    first, second = page_payload(), graphql_payload()
    first["pagination"]["nbResultsTotal"] = 7
    second["pagination"]["nbResultsTotal"] = 7

    collector.add(first)
    assert (collector.received, collector.total, collector.wants_more) == (4, 7, True)

    collector.add(second)
    assert (collector.received, collector.wants_more) == (7, False)
    assert list(collector.listings) == [
        "4774475",
        "293000",
        "9560061",
        "14367401",
        "8509591",
        "2637668",
        "14210788",
    ]


def test_collector_stops_at_the_limit() -> None:
    collector = SearchCollector(SearchQuery(location="Mykonos", limit=3))

    collector.add(page_payload())

    assert list(collector.listings) == ["4774475", "293000", "9560061"]
    assert collector.wants_more is False


def test_collector_keeps_a_repeated_property_once() -> None:
    # Booking's later batches can repeat properties of the server-rendered first batch.
    collector = SearchCollector(SearchQuery(location="Mykonos", limit=40))
    repeat = page_payload()
    repeat["results"] = repeat["results"][:2]

    collector.add(page_payload())
    collector.add(repeat)

    assert len(collector.listings) == 4
    assert collector.received == 6


def test_collector_stops_on_an_empty_batch() -> None:
    collector = SearchCollector(SearchQuery(location="Mykonos", limit=40))
    empty = page_payload()
    empty["results"] = []

    collector.add(page_payload())
    assert collector.wants_more is True  # 4 of 41
    collector.add(empty)
    assert collector.wants_more is False


def test_collector_trusts_the_sites_type_filter() -> None:
    # The villa filter was applied by Booking; the hotel that sells villas stays.
    collector = SearchCollector(SearchQuery(location="Mykonos", property_types=["villa"]))

    collector.add(page_payload())

    assert "293000" in collector.listings
    assert len(collector.listings) == 4


def test_collector_filters_by_type_when_the_site_did_not() -> None:
    payload = page_payload()
    payload["appliedFilterOptions"] = []
    collector = SearchCollector(SearchQuery(location="Mykonos", property_types=["villa"]))

    collector.add(payload)
    collector.add(graphql_payload())  # later batches follow the first one's verdict

    assert "293000" not in collector.listings
    assert {listing.property_type for listing in collector.listings.values()} == {"villa"}
    assert len(collector.listings) == 6


def test_collector_applies_minimum_price_and_stars() -> None:
    priced = SearchCollector(SearchQuery(location="Mykonos", min_price=400))
    starred = SearchCollector(SearchQuery(location="Mykonos", min_stars=4))

    priced.add(page_payload())
    starred.add(page_payload())

    assert list(priced.listings) == ["9560061", "14367401"]  # 422.19 and 1020.33 a night
    assert list(starred.listings) == ["4774475", "293000"]  # Villa Joy is unrated, Thalia has 3


def test_unknown_price_or_rating_fails_a_minimum() -> None:
    listing = search_listing("9560061").model_copy(update={"price_per_night": None})

    assert matches_query(listing, SearchQuery(location="x"), check_type=True)
    assert not matches_query(listing, SearchQuery(location="x", min_price=1), check_type=False)
    assert not matches_query(listing, SearchQuery(location="x", min_stars=1), check_type=False)


# ---------------------------------------------------------------- property pages


def test_property_page_completes_the_search_listing() -> None:
    summary = search_listing("14367401")

    detail = parse_property_page(fixture_text("property_thalia_luxe_villa.html"), summary)

    assert detail.detail_fetched is True
    assert detail.source_id == "14367401"
    assert detail.url == "https://www.booking.com/hotel/gr/thalia-luxe-4-bedroom-pool-villa.html"
    assert detail.name == "Thalia Luxe 4-Bedroom Pool Villa"
    assert detail.property_type == "villa"
    assert detail.address == "Kanalia, Mikonos, 84600, Greece"
    assert detail.city == "Mikonos"
    assert detail.region == "Mykonos"
    assert detail.country_code == "GR"
    assert (detail.lat, detail.lng) == (37.433416, 25.315182)
    assert detail.star_rating == 3.0
    assert (detail.review_score, detail.review_count) == (9.4, 6)
    # The page was opened without dates: the price stays the one the search found.
    assert (detail.price_per_night, detail.currency) == (1020.33, "USD")
    assert detail.scraped_at >= summary.scraped_at


def test_property_description_keeps_its_paragraphs() -> None:
    detail = parse_property_page(
        fixture_text("property_thalia_luxe_villa.html"), search_listing("14367401")
    )

    assert detail.description is not None
    paragraphs = detail.description.split("\n\n")
    assert len(paragraphs) == 5
    assert paragraphs[0].startswith(
        "Thalia Luxe 4-Bedroom Pool Villa in Kanalia: This newly renovated villa in Kanalia"
    )
    assert paragraphs[1].startswith("Pool, terrace and balcony: Guests have access to a pool")
    assert "<" not in detail.description


def test_property_gallery_photos() -> None:
    detail = parse_property_page(
        fixture_text("property_thalia_luxe_villa.html"), search_listing("14367401")
    )

    assert len(detail.photos) == 25
    assert len({photo.url for photo in detail.photos}) == 25
    assert all("/max1280x900/" in photo.url for photo in detail.photos)
    first = detail.photos[0]
    assert first.url == THALIA_PHOTO
    assert first.caption == "a pool with chairs and umbrellas on a patio"
    assert first.room == "pool"
    assert (first.width, first.height) == (1280, 853)  # 6116x4077 original
    rooms = [photo.room for photo in detail.photos]
    assert rooms[1] == "bathroom"
    assert {"pool", "bathroom", "bedroom", "dining"} <= set(rooms)
    # "Pool Villa" in the property name must not turn every photo into a pool photo.
    assert rooms.count("pool") == 5


def test_portrait_photo_size_is_bounded_by_the_height() -> None:
    stub = Listing(source="booking", source_id="14210788", url="https://x.test/", name="x")

    detail = parse_property_page(fixture_text("property_vasilikis_villa.html"), stub)

    portrait = detail.photos[1]
    assert portrait.caption == "a bedroom with a bed with towels on it"
    assert (portrait.width, portrait.height) == (600, 900)


def test_property_facilities_become_amenities() -> None:
    detail = parse_property_page(
        fixture_text("property_thalia_luxe_villa.html"), search_listing("14367401")
    )

    assert len(detail.amenities) == 21
    assert len(set(detail.amenities)) == 21
    assert {"Air conditioning", "Private pool", "Sea view", "Kitchen", "Airport shuttle"} <= set(
        detail.amenities
    )


def test_trader_contact_in_the_page_data_is_not_published() -> None:
    # The state holds a legal entity's email and phone that the page does not display.
    html = fixture_text("property_thalia_luxe_villa.html")
    assert "trader@example.invalid" in html

    detail = parse_property_page(html, search_listing("14367401"))

    assert detail.emails == []
    assert detail.phone is None
    assert detail.website is None


def test_host_name_is_read_where_the_page_shows_a_host() -> None:
    stub = Listing(
        source="booking",
        source_id="11606344",
        url="https://www.booking.com/hotel/gr/florindas-studio-mykono-town.html",
        name="placeholder from an import",
    )

    detail = parse_property_page(fixture_text("property_my_white_studio.html"), stub)

    assert detail.host_name == "Florinda"
    assert detail.name == "My White Studio Mykono Town"
    assert detail.property_type == "apartment"
    assert (detail.review_score, detail.review_count) == (9.5, 44)
    assert len(detail.photos) == 12
    assert len(detail.amenities) == 44
    assert detail.price_per_night is None


def test_host_named_only_in_the_data_is_not_reported() -> None:
    # The state names a host ("VASILIKI") but this page renders no host block.
    html = fixture_text("property_vasilikis_villa.html")
    assert '"name":"VASILIKI"' in html

    detail = parse_property_page(html, search_listing("14210788"))

    assert detail.host_name is None
    assert detail.address == "Αγίου Δημητρίου, Kalafatis, 846 00, Greece"


def test_property_page_for_another_hotel_is_rejected() -> None:
    wrong = search_listing("4774475")

    with pytest.raises(SourceError, match="hotel 14367401, expected 4774475"):
        parse_property_page(fixture_text("property_thalia_luxe_villa.html"), wrong)


def test_property_state_without_the_property_names_it() -> None:
    html = state_page({"ROOT_QUERY": {"__typename": "Query"}})

    with pytest.raises(SourceError, match="'Property:' entity"):
        parse_property_page(html, search_listing("14367401"))


def test_bare_property_state_keeps_the_search_values() -> None:
    summary = search_listing("14367401")
    html = state_page({'Property:{"id":14367401}': {"__typename": "Property", "id": 14367401}})

    detail = parse_property_page(html, summary)

    assert detail.detail_fetched is True
    assert detail.description is None
    assert detail.amenities == []
    assert detail.host_name is None
    expected = summary.model_dump(exclude={"detail_fetched", "scraped_at"})
    assert detail.model_dump(exclude={"detail_fetched", "scraped_at"}) == expected


def test_description_falls_back_to_the_schema_org_summary() -> None:
    html = fixture_text("property_thalia_luxe_villa.html")
    start = html.index('<p data-testid="property-description"')
    without_block = html[:start] + html[html.index("</p>", start) + len("</p>") :]
    assert property_description(without_block) is None

    detail = parse_property_page(without_block, search_listing("14367401"))

    assert detail.description == (
        "Thalia Luxe 4-Bedroom Pool Villa offers accommodations in Mikonos, a 15-minute walk "
        "from Korfos and 2.7 miles from Mykonos Windmills."
    )
