"""Agoda adapter: the pure half (suggestions, search URL, result and property payloads) against
trimmed captures of what the site answered on 2026-11-14."""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from staylens.errors import SourceError
from staylens.schemas.leads import Listing, SearchQuery
from staylens.sources.agoda import (
    ACCOMMODATION_TYPES,
    Destination,
    PropertyDetail,
    ResultCollector,
    accommodation_type_ids,
    agoda_locale,
    largest_image_url,
    matches_query,
    merge_detail,
    parse_property_details,
    parse_search_property,
    parse_search_response,
    parse_secondary_data,
    parse_suggestions,
    property_url,
    request_page_number,
    result_operation,
    search_url,
    suggest_url,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "agoda"
SEMINYAK = Destination("area", 27988, "Seminyak, Bali")
TODAY = date(2026, 11, 14)


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def by_id(listings: list[Listing], source_id: str) -> Listing:
    return next(listing for listing in listings if listing.source_id == source_id)


def url_params(url: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


@pytest.fixture
def city_page() -> Any:
    return load("search_city_villas.json")


@pytest.fixture
def kono(city_page: Any) -> Listing:
    """Kono Villas & Resort as the search found it; the property fixtures are its page."""
    return by_id(parse_search_response(city_page).listings, "86198830")


# ---------------------------------------------------------------- destination


def test_area_suggestion_resolves_to_the_area_id() -> None:
    destinations = parse_suggestions(load("suggest_seminyak_bali.json"))
    # The "did you mean" row and the area row point at the same place; hotel rows are no place.
    assert destinations == [Destination("area", 27988, "Seminyak, Bali")]


def test_city_suggestions_keep_the_sites_order() -> None:
    destinations = parse_suggestions(load("suggest_bali.json"))
    assert [(d.kind, d.object_id, d.name) for d in destinations] == [
        ("city", 17193, "Bali"),
        ("city", 88776, "Balikpapan"),
        ("area", 70011, "Balikpapan City Center"),
    ]


def test_suggestions_with_only_single_properties_give_no_destination() -> None:
    payload = load("suggest_seminyak_bali.json")
    payload["ViewModelList"] = [row for row in payload["ViewModelList"] if row["IsHotel"]]
    assert len(payload["ViewModelList"]) == 2
    assert parse_suggestions(payload) == []


def test_suggestion_payload_without_its_list_names_what_is_missing() -> None:
    with pytest.raises(SourceError, match="ViewModelList"):
        parse_suggestions({"SuggestionList": []})


def test_suggest_url_carries_the_escaped_location_and_locale() -> None:
    url = suggest_url("Seminyak, Bali", "en")
    assert url.startswith("https://www.agoda.com/api/cronos/search/GetUnifiedSuggestResult/")
    assert "/en-us/?" in url
    assert url_params(url) == {"searchText": "Seminyak, Bali"}
    assert " " not in url


@pytest.mark.parametrize(
    ("language", "locale"),
    [("en", "en-us"), ("id", "id-id"), ("ja", "ja-jp"), ("pt-BR", "pt-br"), ("en_GB", "en-gb")],
)
def test_locale_for_a_query_language(language: str, locale: str) -> None:
    assert agoda_locale(language) == locale


# ---------------------------------------------------------------- search URL


def test_search_url_defaults_to_a_stay_thirty_days_out() -> None:
    url = search_url(SEMINYAK, SearchQuery(location="Seminyak, Bali"), today=TODAY)
    assert url.startswith("https://www.agoda.com/search?")
    assert url_params(url) == {
        "area": "27988",
        "checkIn": "2026-12-14",
        "los": "2",
        "rooms": "1",
        "adults": "2",
        "children": "0",
        "locale": "en-us",
        "currency": "USD",
    }


def test_search_url_follows_the_query() -> None:
    query = SearchQuery(
        location="Bali",
        checkin=date(2027, 2, 1),
        nights=5,
        adults=4,
        currency="eur",
        language="de",
    )
    params = url_params(search_url(Destination("city", 17193, "Bali"), query, today=TODAY))
    assert params["city"] == "17193"
    assert "area" not in params
    assert params["checkIn"] == "2027-02-01"
    assert (params["los"], params["adults"]) == ("5", "4")
    assert (params["currency"], params["locale"]) == ("EUR", "de-de")


def test_property_types_become_the_sites_accommodation_filter() -> None:
    query = SearchQuery(location="Seminyak, Bali", property_types=["villa"])
    url = search_url(SEMINYAK, query, today=TODAY)
    # Written the way the site's own filter panel writes it: plain commas.
    assert "hotelAccom=28,30,122" in url
    both = SearchQuery(location="x", property_types=["villa", "apartment"])
    assert accommodation_type_ids(both.property_types) == [28, 29, 30, 120, 122]


def test_a_type_agoda_has_no_filter_for_is_left_to_the_local_check() -> None:
    # Filtering site-side on "villa" alone would hide every "other" listing.
    assert accommodation_type_ids(["villa", "other"]) == []
    query = SearchQuery(location="x", property_types=["villa", "other"])
    assert "hotelAccom" not in url_params(search_url(SEMINYAK, query, today=TODAY))


def test_minimum_stars_select_every_class_from_its_floor_up() -> None:
    def stars(minimum: float | None) -> str | None:
        query = SearchQuery(location="x", min_stars=minimum)
        return url_params(search_url(SEMINYAK, query, today=TODAY)).get("hotelStarRating")

    assert stars(4.5) == "5,4"
    assert stars(3) == "5,4,3"
    assert stars(5) == "5"
    assert stars(0.5) is None
    assert stars(None) is None


def test_type_table_agrees_with_the_filter_panel_of_a_real_result(city_page: Any) -> None:
    groups = city_page["data"]["citySearch"]["aggregation"]["matrixGroupResults"]
    panel = {
        item["id"]: item["name"]
        for group in groups
        if group["matrixGroup"] == "AccommodationType"
        for item in group["matrixItemResults"]
    }
    shared = panel.keys() & ACCOMMODATION_TYPES.keys()
    assert len(shared) >= 25
    assert {type_id: panel[type_id] for type_id in shared} == {
        type_id: ACCOMMODATION_TYPES[type_id] for type_id in shared
    }


# ---------------------------------------------------------------- search results


def test_city_search_listing_values(city_page: Any, kono: Listing) -> None:
    page = parse_search_response(city_page)
    assert [listing.source_id for listing in page.listings] == ["86198830", "21915690", "85285274"]
    assert page.total == 11209
    assert page.exhausted is False

    assert kono.source == "agoda"
    assert kono.lead_id == "agoda:86198830"
    assert kono.url == "https://www.agoda.com/kono-villas-h82269695/hotel/bali-id.html"
    assert kono.name == "Kono Villas & Resort"
    assert kono.property_type == "villa"
    assert kono.address == "Uluwatu, Bali, Indonesia"
    assert kono.city == "Bali"
    assert kono.country_code == "ID"
    assert (kono.lat, kono.lng) == (-8.8098345, 115.17709)
    assert kono.star_rating == 5.0
    assert kono.review_score == 8.7
    assert kono.review_count == 167
    # "Per night before taxes and fees", as on the result card; 51.57 with them.
    assert (kono.price_per_night, kono.currency) == (43.68, "USD")
    assert kono.detail_fetched is False
    assert kono.description is None
    assert kono.emails == []


def test_search_photos_are_absolute_and_carry_caption_rooms(city_page: Any, kono: Listing) -> None:
    assert len(kono.photos) == 10
    assert kono.photos[0].url == (
        "https://pix8.agoda.net/hotelImages/86198830/0/75fa99c2aa8049efd48b4ed46d1db884.jpeg?ce=3"
    )
    # An image Agoda relays from another host stays at the size the payload offered.
    assert kono.photos[1].url.startswith("https://q-xx.bstatic.com/xdata/images/hotel/max500/")
    assert all(photo.url.startswith("https://") for photo in kono.photos)

    beachfront = by_id(parse_search_response(city_page).listings, "85285274")
    described = [(photo.caption, photo.room) for photo in beachfront.photos[:4]]
    assert described == [
        ("Swimming pool", "pool"),
        ("Bed", "bedroom"),
        ("Restaurant", "dining"),
        (None, None),
    ]


def test_sold_out_property_is_kept_without_a_price(city_page: Any) -> None:
    sold_out = by_id(parse_search_response(city_page).listings, "21915690")
    assert sold_out.name == "Best Location 7 Bed/7.5 Bath Pool Villa/near beach"
    assert sold_out.price_per_night is None
    assert sold_out.currency is None
    assert sold_out.review_score == 9.7
    assert len(sold_out.photos) == 10


def test_area_search_answers_are_read_like_city_ones() -> None:
    payload = load("search_area_villas.json")
    assert result_operation(payload) == "areaSearch"
    page = parse_search_response(payload)
    assert [(item.source_id, item.property_type) for item in page.listings] == [
        ("161870", "villa"),  # Agoda calls it a "Resort villa"
        ("548469", "resort"),
    ]
    assert page.total == 2697


def test_padding_properties_are_dropped_and_end_the_results() -> None:
    page = parse_search_response(load("search_padded_page.json"))
    # Three entries in the payload: one real match and two unrelated hotels the site appended.
    assert [listing.name for listing in page.listings] == ["La Merry Yacht cruise"]
    assert page.exhausted is True
    assert page.total == 7


def test_unreviewed_property_has_no_score_instead_of_zero() -> None:
    yacht = parse_search_response(load("search_padded_page.json")).listings[0]
    assert yacht.review_score is None
    assert yacht.review_count is None
    assert yacht.star_rating == 2.0
    assert yacht.price_per_night == 2673.41


def test_zero_scores_and_stars_mean_unrated(city_page: Any) -> None:
    item = city_page["data"]["citySearch"]["properties"][0]
    item["content"]["informationSummary"]["rating"] = 0.0
    item["content"]["reviews"]["cumulative"] = {"reviewCount": 0, "score": 0.0}
    listing = parse_search_property(item)
    assert listing is not None
    assert listing.star_rating is None
    assert listing.review_score is None
    assert listing.review_count == 0


def test_listing_survives_without_its_optional_parts(city_page: Any) -> None:
    item = city_page["data"]["citySearch"]["properties"][0]
    summary = item["content"]["informationSummary"]
    bare = {
        "propertyId": item["propertyId"],
        "content": {
            "informationSummary": {
                "displayName": summary["displayName"],
                "propertyLinks": summary["propertyLinks"],
            }
        },
        "pricing": None,
    }
    listing = parse_search_property(bare)
    assert listing is not None
    assert (listing.source_id, listing.name) == ("86198830", "Kono Villas & Resort")
    assert listing.url.endswith("/kono-villas-h82269695/hotel/bali-id.html")
    assert listing.property_type is None
    assert listing.address is None
    assert listing.country_code is None
    assert (listing.lat, listing.lng) == (None, None)
    assert listing.price_per_night is None
    assert listing.photos == []


def test_one_unreadable_property_does_not_fail_the_page(city_page: Any) -> None:
    properties = city_page["data"]["citySearch"]["properties"]
    del properties[1]["content"]["informationSummary"]["propertyLinks"]
    page = parse_search_response(city_page)
    assert [listing.source_id for listing in page.listings] == ["86198830", "85285274"]


def test_page_of_only_unreadable_properties_is_a_site_change(city_page: Any) -> None:
    for item in city_page["data"]["citySearch"]["properties"]:
        del item["content"]["informationSummary"]["propertyLinks"]
    with pytest.raises(SourceError, match="propertyLinks"):
        parse_search_response(city_page)


def test_all_inclusive_price_is_used_when_the_site_gives_no_other(city_page: Any) -> None:
    item = city_page["data"]["citySearch"]["properties"][0]
    per_night = item["pricing"]["offers"][0]["roomOffers"][0]["room"]["pricing"][0]["price"]
    per_night["perRoomPerNight"]["exclusive"] = None
    listing = parse_search_property(item)
    assert listing is not None
    assert (listing.price_per_night, listing.currency) == (51.57, "USD")


def test_search_answer_without_a_result_container_is_refused() -> None:
    other = {"data": {"priceTrendSearch": {"PriceTrendSearchDetails": {"cityId": 17193}}}}
    assert result_operation(other) is None
    with pytest.raises(SourceError, match=r"data\.citySearch nor data\.areaSearch"):
        parse_search_response(other)


def test_result_container_without_properties_is_refused(city_page: Any) -> None:
    del city_page["data"]["citySearch"]["properties"]
    with pytest.raises(SourceError, match="citySearch response has no properties"):
        parse_search_response(city_page)


def test_property_without_a_type_label_is_named_by_the_answers_filter_panel() -> None:
    payload = load("search_area_unlabelled.json")
    summaries = [
        item["content"]["informationSummary"]
        for item in payload["data"]["areaSearch"]["properties"]
    ]
    # This shape of the payload carries the numeric type only.
    assert all("accommodation" not in summary for summary in summaries)
    assert [summary["accommodationType"] for summary in summaries] == [28, 30, 122]
    page = parse_search_response(payload)
    assert [listing.property_type for listing in page.listings] == ["villa", "villa", "villa"]


def test_type_id_alone_still_gives_a_type_when_the_panel_is_missing() -> None:
    payload = load("search_area_unlabelled.json")
    del payload["data"]["areaSearch"]["aggregation"]
    page = parse_search_response(payload)
    assert [listing.property_type for listing in page.listings] == ["villa", "villa", "villa"]
    item = payload["data"]["areaSearch"]["properties"][0]
    item["content"]["informationSummary"]["accommodationType"] = 999999
    unknown = parse_search_property(item)
    assert unknown is not None
    assert unknown.property_type is None


def test_prices_still_being_computed_are_counted_and_left_empty() -> None:
    page = parse_search_response(load("search_area_unlabelled.json"))
    assert page.pending_prices == 2
    priced = [(listing.source_id, listing.price_per_night) for listing in page.listings]
    assert priced == [("60730074", 107.66), ("84548552", None), ("823125", None)]
    assert parse_search_response(load("search_area_unlabelled_refresh.json")).pending_prices == 1


def test_page_number_is_read_from_the_search_request() -> None:
    post_data = (FIXTURES / "search_area_villas.request.json").read_text(encoding="utf-8")
    assert request_page_number(post_data) == 3
    assert request_page_number(None) is None
    assert request_page_number("not json") is None
    assert request_page_number('{"operationName": "priceTrendSearch", "variables": {}}') is None


# ---------------------------------------------------------------- collecting pages


def villas(**extra: Any) -> SearchQuery:
    return SearchQuery(location="Seminyak, Bali", property_types=["villa"], **extra)


def test_collector_stops_at_the_limit_and_returns_no_more(city_page: Any) -> None:
    collector = ResultCollector(villas(limit=2))
    collector.add(1, city_page)
    assert collector.done is True
    assert [listing.source_id for listing in collector.listings()] == ["86198830", "21915690"]


def test_collector_goes_on_while_pages_bring_new_matches(city_page: Any) -> None:
    collector = ResultCollector(villas(limit=60))
    collector.add(1, city_page)
    assert collector.done is False
    collector.add(2, load("search_area_villas.json"))
    assert collector.done is False
    # Three villas, then one more; the resort on the second page is not what was asked for.
    assert [listing.source_id for listing in collector.listings()] == [
        "86198830",
        "21915690",
        "85285274",
        "161870",
    ]


def test_refresh_of_a_page_fills_in_prices_without_counting_as_a_page() -> None:
    collector = ResultCollector(villas(limit=60))
    collector.add(9, load("search_area_unlabelled.json"))
    assert collector.pending_prices == 2
    assert collector.is_new_page(9) is False
    assert collector.is_new_page(10) is True

    collector.add(9, load("search_area_unlabelled_refresh.json"))
    assert collector.pending_prices == 1
    assert collector.done is False
    listings = collector.listings()
    assert [listing.source_id for listing in listings] == ["60730074", "84548552", "823125"]
    assert [listing.price_per_night for listing in listings] == [107.66, 193.67, None]


def test_listing_priced_only_by_a_refresh_can_still_pass_the_price_filter() -> None:
    collector = ResultCollector(villas(min_price=150))
    collector.add(9, load("search_area_unlabelled.json"))
    assert collector.listings() == []
    collector.add(9, load("search_area_unlabelled_refresh.json"))
    assert [listing.source_id for listing in collector.listings()] == ["84548552"]


def test_padded_page_ends_the_search() -> None:
    collector = ResultCollector(SearchQuery(location="Bali"))
    collector.add(1, load("search_padded_page.json"))
    assert collector.done is True
    assert [listing.name for listing in collector.listings()] == ["La Merry Yacht cruise"]


def test_page_that_repeats_known_properties_ends_the_search(city_page: Any) -> None:
    collector = ResultCollector(villas())
    collector.add(1, city_page)
    collector.add(2, city_page)
    assert collector.done is True
    assert len(collector.listings()) == 3


def test_three_pages_in_a_row_without_a_match_end_the_search(city_page: Any) -> None:
    collector = ResultCollector(villas(min_price=5000))
    collector.add(1, city_page)
    collector.add(2, load("search_area_villas.json"))
    assert collector.done is False
    collector.add(3, load("search_area_unlabelled.json"))
    assert collector.done is True
    assert collector.listings() == []


def test_site_filtered_page_without_a_recognisable_type_is_a_site_change(city_page: Any) -> None:
    for item in city_page["data"]["citySearch"]["properties"]:
        summary = item["content"]["informationSummary"]
        summary["accommodation"]["accommodationName"] = "Maison de vacances"
    with pytest.raises(SourceError, match="none of them could be recognised"):
        ResultCollector(villas()).add(1, city_page)


def test_locally_filtered_search_may_simply_find_nothing(city_page: Any) -> None:
    # "other" has no Agoda filter, so a page of villas is an ordinary miss, not a site change.
    collector = ResultCollector(SearchQuery(location="Bali", property_types=["other"]))
    collector.add(1, city_page)
    assert collector.listings() == []
    assert collector.done is False


# ---------------------------------------------------------------- local filter


def test_local_type_check_drops_what_the_site_filter_let_through() -> None:
    listings = parse_search_response(load("search_area_villas.json")).listings
    villas = SearchQuery(location="Seminyak, Bali", property_types=["villa"])
    assert [item.source_id for item in listings if matches_query(item, villas)] == ["161870"]
    anything = SearchQuery(location="Seminyak, Bali")
    assert all(matches_query(item, anything) for item in listings)


def test_listing_of_unknown_type_counts_as_other() -> None:
    yacht = parse_search_response(load("search_padded_page.json")).listings[0]
    assert yacht.property_type is None
    assert matches_query(yacht, SearchQuery(location="Bali", property_types=["other"]))
    assert not matches_query(yacht, SearchQuery(location="Bali", property_types=["villa"]))


def test_minimum_price_is_inclusive_and_excludes_unpriced_listings(city_page: Any) -> None:
    listings = parse_search_response(city_page).listings

    def kept(minimum: float) -> list[str]:
        query = SearchQuery(location="Bali", min_price=minimum)
        return [item.source_id for item in listings if matches_query(item, query)]

    assert kept(43.68) == ["86198830", "85285274"]
    assert kept(43.69) == ["85285274"]
    assert kept(60) == []
    # No minimum asked: the sold-out villa has no price to compare but still is a lead.
    assert kept(0) == ["86198830", "21915690", "85285274"]


def test_minimum_stars_are_inclusive(city_page: Any) -> None:
    listings = parse_search_response(city_page).listings

    def kept(minimum: float) -> list[str]:
        query = SearchQuery(location="Bali", min_stars=minimum)
        return [item.source_id for item in listings if matches_query(item, query)]

    assert kept(4.5) == ["86198830", "21915690", "85285274"]
    assert kept(5) == ["86198830", "21915690"]


# ---------------------------------------------------------------- photos


def test_widest_offered_variant_wins() -> None:
    variants = [
        "//q-xx.bstatic.com/xdata/images/hotel/max300/823991347.jpg?k=0971&o=",
        "//q-xx.bstatic.com/xdata/images/hotel/max1024x768/823991347.jpg?k=0971&o=",
        "//q-xx.bstatic.com/xdata/images/hotel/max500/823991347.jpg?k=0971&o=",
    ]
    assert largest_image_url(variants) == (
        "https://q-xx.bstatic.com/xdata/images/hotel/max1024x768/823991347.jpg?k=0971&o="
    )


def test_agoda_hosted_image_is_requested_as_the_original() -> None:
    image = "//pix8.agoda.net/hotelImages/86198830/0/75fa99c2aa8049efd48b4ed46d1db884.jpeg"
    variants = [f"{image}?ce=3&s=98x98&ar=1x1", f"{image}?ce=3&s=1024x768", f"{image}?ce=3&s=80x60"]
    assert largest_image_url(variants) == f"https:{image}?ce=3"


def test_no_usable_variant_means_no_photo() -> None:
    assert largest_image_url([]) is None
    assert largest_image_url(["", None, "   "]) is None


# ---------------------------------------------------------------- property page


def test_secondary_data_values() -> None:
    detail = parse_secondary_data(load("property_86198830_secondary.json"))
    assert detail.property_id == "86198830"
    assert detail.property_type == "villa"
    assert detail.address == (
        "Jl. Goa Gong, Ungasan, Kec. Kuta Sel., Kabupaten Badung, Bali, Kono Villas & Resort, "
        "Uluwatu, Bali, Indonesia, 80361"
    )
    assert (detail.city, detail.country_code) == ("Bali", "ID")
    assert detail.coordinates == (-8.8098345, 115.17709)
    assert detail.star_rating == 5.0
    assert (detail.review_score, detail.review_count) == (8.7, 168)
    assert detail.host_name == "Kono Villas"


def test_description_is_plain_text_with_its_paragraphs() -> None:
    description = parse_secondary_data(load("property_86198830_secondary.json")).description
    assert description is not None
    assert description.startswith(
        "Kono Villas & Resort\n\nEnjoy all that Kono Villas & Resort has to offer! Free internet"
    )
    assert "<" not in description
    assert "&amp;" not in description
    assert len(description) == 2107
    assert "\n\n\n" not in description


def test_amenities_are_what_the_property_has() -> None:
    amenities = parse_secondary_data(load("property_86198830_secondary.json")).amenities
    assert len(amenities) == 59
    assert amenities[:4] == [
        "Free Wi-Fi in all rooms!",
        "Internet",
        "Internet services",
        "Wi-Fi in public areas",
    ]
    assert "Air conditioning" in amenities
    # Listed twice by the site (under "Access" and under "Available in all rooms").
    assert amenities.count("Fire extinguisher") == 1
    # Listed with "available": false: the property does not offer them.
    assert "Pets allowed" not in amenities
    assert "Free bottled water" not in amenities
    # Languages the staff speaks are not amenities.
    assert "English" not in amenities


def test_gallery_photos_are_largest_and_classified() -> None:
    payload = load("property_86198830_secondary.json")
    photos = parse_secondary_data(payload).photos
    # 18 gallery entries, two of them pictures of nearby beaches.
    assert len(payload["mosaicInitData"]["images"]) == 18
    assert len(photos) == 16
    assert not any("km from property" in (photo.caption or "") for photo in photos)
    assert len({photo.url for photo in photos}) == 16

    first = photos[0]
    assert first.url == (
        "https://pix8.agoda.net/hotelImages/86198830/0/75fa99c2aa8049efd48b4ed46d1db884.jpeg?ce=3"
    )
    assert (first.caption, first.room) == ("Facilities", "amenity")
    assert photos[1].url.startswith("https://q-xx.bstatic.com/xdata/images/hotel/max1024x768/")

    labelled = {(photo.caption, photo.room) for photo in photos}
    assert ("Exterior view", "exterior") in labelled
    assert ("Dining", "dining") in labelled
    assert ("Other", None) in labelled
    # Room-type names say what is sold, not what is shown: a room photo stays a room photo.
    assert ("Two Bed Ocean View Suite with Infinity Pool", "bedroom") in labelled


def test_both_property_payloads_describe_the_same_property() -> None:
    secondary = parse_secondary_data(load("property_86198830_secondary.json"))
    details = parse_property_details(load("property_86198830_details.json"))
    assert [photo.url for photo in details.photos] == [photo.url for photo in secondary.photos]
    assert [photo.room for photo in details.photos] == [photo.room for photo in secondary.photos]
    assert details.amenities == secondary.amenities
    assert details.address == secondary.address
    assert details.coordinates == secondary.coordinates
    assert (details.review_score, details.review_count) == (8.7, 168)
    assert details.host_name == "Kono Villas"
    assert details.property_type == "villa"
    # The GraphQL answer only has the short description.
    assert details.description is not None
    assert details.description.startswith("The car parking and the Wi-Fi are always free")
    assert len(details.description) < len(secondary.description or "")


def test_property_payload_without_its_container_names_what_is_missing() -> None:
    with pytest.raises(SourceError, match="hotelInfo"):
        parse_secondary_data({"aboutHotel": {}})
    with pytest.raises(SourceError, match=r"propertyDetailsSearch\.propertyDetails\[0\]"):
        parse_property_details({"data": {"propertyDetailsSearch": {"propertyDetails": []}}})


def test_property_payload_with_only_its_container_still_parses() -> None:
    detail = parse_secondary_data({"hotelId": 86198830, "hotelInfo": {"name": "Kono Villas"}})
    assert detail == PropertyDetail(property_id="86198830")
    payload = load("property_86198830_details.json")
    content = payload["data"]["propertyDetailsSearch"]["propertyDetails"][0]["contentDetail"]
    for key in ("contentImages", "contentFeatures", "hostProfile", "contentInformation"):
        del content[key]
    trimmed = parse_property_details(payload)
    assert trimmed.photos == []
    assert trimmed.amenities == []
    assert trimmed.host_name is None
    assert trimmed.description is None
    assert trimmed.address is not None


# ---------------------------------------------------------------- detail merge


def test_detail_enriches_the_search_listing(kono: Listing) -> None:
    secondary = parse_secondary_data(load("property_86198830_secondary.json"))
    details = parse_property_details(load("property_86198830_details.json"))
    full = merge_detail(kono, [secondary, details])

    assert full.detail_fetched is True
    assert full.lead_id == kono.lead_id
    assert (full.url, full.name) == (kono.url, kono.name)
    assert len(full.photos) == 16
    assert full.description == secondary.description
    assert len(full.amenities) == 59
    assert full.host_name == "Kono Villas"
    assert full.address is not None
    assert full.address.startswith("Jl. Goa Gong, Ungasan")
    assert full.review_count == 168
    # The stay price only exists in the search result.
    assert (full.price_per_night, full.currency) == (43.68, "USD")
    # Agoda shows no direct contact for a property.
    assert (full.phone, full.website, full.emails) == (None, None, [])
    assert full.scraped_at >= kono.scraped_at


def test_second_payload_fills_what_the_first_lacks(kono: Listing) -> None:
    payload = load("property_86198830_secondary.json")
    del payload["aboutHotel"]["hotelDesc"]
    del payload["mosaicInitData"]
    secondary = parse_secondary_data(payload)
    details = parse_property_details(load("property_86198830_details.json"))
    full = merge_detail(kono, [secondary, details])
    assert full.description == details.description
    assert len(full.photos) == 16
    assert full.host_name == "Kono Villas"


def test_detail_that_says_nothing_keeps_the_search_values(kono: Listing) -> None:
    full = merge_detail(kono, [PropertyDetail(property_id="86198830")])
    assert full.detail_fetched is True
    assert full.photos == kono.photos
    assert full.address == "Uluwatu, Bali, Indonesia"
    assert (full.lat, full.lng, full.star_rating) == (kono.lat, kono.lng, kono.star_rating)
    assert full.description is None


def test_answer_for_another_property_is_refused(kono: Listing) -> None:
    payload = copy.deepcopy(load("property_86198830_secondary.json"))
    payload["hotelId"] = 161870
    with pytest.raises(SourceError, match="161870"):
        merge_detail(kono, [parse_secondary_data(payload)])


def test_property_url_pins_the_language_once() -> None:
    plain = "https://www.agoda.com/kono-villas-h82269695/hotel/bali-id.html"
    assert property_url(plain, "en-us") == f"{plain}?locale=en-us"
    visited = f"{plain}?checkIn=2026-12-14&locale=id-id&los=2"
    assert url_params(property_url(visited, "en-us")) == {
        "checkIn": "2026-12-14",
        "los": "2",
        "locale": "en-us",
    }
