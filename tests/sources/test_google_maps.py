"""Google Maps adapter: what recorded captures parse to, and the rules around them (website
clean-up, place links, name matching, completing a listing).

Fixtures are trimmed live captures (tokens, tracking attributes, class names and reviewers
removed): search responses for Palm Jumeirah and Mykonos, two searches that landed on a single
place, one place response, a result feed, two place panels and one photo gallery.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from staylens.errors import SourceError
from staylens.schemas.leads import Listing, Photo
from staylens.sources.base import PlaceFinder
from staylens.sources.google_maps import (
    MATCH_THRESHOLD,
    MAX_DETAIL_PHOTOS,
    GoogleMapsSource,
    PlaceData,
    best_match,
    clean_website,
    complete_listing,
    feature_id_to_cid,
    large_photo_url,
    merge_places,
    name_similarity,
    name_tokens,
    names_match,
    parse_gallery_photos,
    parse_payload,
    parse_place_panel,
    parse_place_url,
    parse_rating_label,
    parse_search_cards,
    place_url,
    search_url,
    to_listing,
    unwrap_redirect,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "google_maps"

EXOTIC = "0x679e03d030d5f771:0x5dfb30545fbd5b94"
PALM_VILLAS = "0x3e5f1542367624d1:0x1e74ca0be0f5bd0e"
ULTRA_LUXURY = "0x3e5f14da6e7b6635:0x2a77f872bacc492b"
CHEVAL = "0x3e5f6b687585752f:0xd2905b232af33620"
AURUM = "0x3e5f152624992eb5:0xd726386cda90d125"
MAISON_PRIVEE = "0x3e5f1531c6150ef7:0x1d7f21bb070adf11"
KAYU_RAJA = "0x2dd24713c3126e3b:0x14e1a07cb629f0d8"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def by_id(places: list[PlaceData]) -> dict[str | None, PlaceData]:
    return {place.feature_id: place for place in places}


# ---------------------------------------------------------------- redirect links and websites


@pytest.mark.parametrize(
    ("link", "destination"),
    [
        (
            "https://www.google.com/url?q=https://villa-azur.example/en/&sa=U&ved=2ahUKEwj",
            "https://villa-azur.example/en/",
        ),
        ("/url?q=http://villa-azur.example/&opi=79508299", "http://villa-azur.example/"),
        ("//www.google.co.uk/url?url=https%3A%2F%2Fmanor.example%2F", "https://manor.example/"),
        (
            "https://www.google.com/url?q=https%3A%2F%2Fstay.example%2Fbook%3Froom%3D2%26lang%3Den",
            "https://stay.example/book?room=2&lang=en",
        ),
        (
            "https://www.google.com/url?q=https%3A%2F%2Fwww.google.com%2Furl%3Fq%3Dhttps%3A%2F%2Finner.example%2F",
            "https://inner.example/",
        ),
    ],
)
def test_redirect_links_are_unwrapped_to_their_destination(link: str, destination: str) -> None:
    assert unwrap_redirect(link) == destination


@pytest.mark.parametrize(
    "link",
    [
        "https://villa-azur.example/url?q=https://elsewhere.example/",  # not Google's redirector
        "https://www.google.com/url?sa=t",  # no destination to unwrap
        "https://www.google.com/url?q=javascript:alert(1)",
        "https://www.google.com/maps/place/Somewhere",
    ],
)
def test_links_that_are_not_redirects_stay_as_they_are(link: str) -> None:
    assert unwrap_redirect(link) == link


def test_tracking_parameters_are_dropped_and_the_rest_is_kept_verbatim() -> None:
    assert (
        clean_website(
            "https://stay.example/book?utm_source=google&room=2&UTM_Medium=organic"
            "&q=sea+view&gclid=abc&utm_campaign=google+my+business#rates"
        )
        == "https://stay.example/book?room=2&q=sea+view#rates"
    )
    assert clean_website("https://villakayuraja.com/?utm_source=googlemybusiness") == (
        "https://villakayuraja.com/"
    )
    assert clean_website("http://22carat.ae/") == "http://22carat.ae/"


def test_a_redirect_link_to_a_tracked_website_is_unwrapped_then_cleaned() -> None:
    link = "/url?q=https://villa.example/%3Futm_source%3Dgmb%26lang%3Den&sa=U"
    assert clean_website(link) == "https://villa.example/?lang=en"


@pytest.mark.parametrize(
    "link",
    [
        None,
        "",
        "   ",
        "tel:+97145550102",
        "mailto:stay@villa.example",
        "javascript:void(0)",
        "https://www.google.com/maps/place/Villa+Aurum/data=!4m2!3m1!1s0x1:0x2",
        "https://maps.google.com/?cid=123",
        "https://www.google.co.uk/search?q=villa",
        "https://localhost/",
    ],
)
def test_links_that_are_not_a_place_website_are_rejected(link: str | None) -> None:
    assert clean_website(link) is None


def test_a_site_hosted_by_google_is_still_a_website() -> None:
    assert clean_website("https://sites.google.com/view/villa-luna") == (
        "https://sites.google.com/view/villa-luna"
    )


# ---------------------------------------------------------------- place links


def test_a_result_card_link_gives_feature_id_name_and_pin() -> None:
    ref = parse_place_url(
        "https://www.google.com/maps/place/Luxury+Villa+w%2F+Dramatic+View+Private+Beach+%26+Pool"
        "/data=!4m11!3m10!1s0x3e5f1526a55efd63:0x805af285aa813dc1!5m2!4m1!1i2!8m2"
        "!3d25.1189041!4d55.1217308!16s%2Fg%2F11z__2jlsb!17BQ0FF"
        "?authuser=0&hl=en&g_ep=EgoyMDI2MTExMC4wIJJjKgBIAVAD&rclk=1"
    )
    assert ref is not None
    assert ref.feature_id == "0x3e5f1526a55efd63:0x805af285aa813dc1"
    assert ref.name == "Luxury Villa w/ Dramatic View Private Beach & Pool"
    assert (ref.lat, ref.lng) == (25.1189041, 55.1217308)


def test_the_pin_wins_over_the_map_viewport() -> None:
    ref = parse_place_url(
        "https://www.google.com/maps/place/Villa+Kayu+Raja/@-8.6764385,115.1587646,17z"
        f"/data=!3m1!4b1!4m6!3m5!1s{KAYU_RAJA}!8m2!3d-8.6766874!4d115.1588431!16s%2Fg%2F11h09lldq"
        "?hl=en"
    )
    assert ref is not None
    assert (ref.lat, ref.lng) == (-8.6766874, 115.1588431)
    assert ref.name == "Villa Kayu Raja"


def test_the_viewport_is_used_when_the_link_has_no_pin() -> None:
    ref = parse_place_url(
        f"https://www.google.com/maps/place/Villa+Kayu+Raja/@-8.6764385,115.1587646,17z/data=!4m2!3m1!1s{KAYU_RAJA}"
    )
    assert ref is not None
    assert (ref.lat, ref.lng) == (-8.6764385, 115.1587646)


def test_a_percent_encoded_link_and_an_ftid_link_are_understood() -> None:
    encoded = parse_place_url(
        "https://www.google.com/maps/place/Villa+Aurum/data=%214m2%213m1%211s0x3e5f152624992eb5%3A0xd726386cda90d125"
    )
    assert encoded is not None and encoded.feature_id == AURUM
    assert (encoded.lat, encoded.lng) == (None, None)
    ftid = parse_place_url(f"https://www.google.com/maps?ftid={AURUM}&hl=en")
    assert ftid is not None and ftid.feature_id == AURUM
    assert ftid.name is None


@pytest.mark.parametrize(
    "link",
    [
        "https://www.google.com/maps/search/luxury%20villa%20in%20Mykonos?hl=en",
        # A photo viewer link: its first "!1s" block is a photo id, not a place.
        "https://www.google.com/maps/place/Villa+Kayu+Raja/@-8.67,115.15,3a,75y,90t/data=!3m8!1e2!3m6!1sCIABIhB7vBXsrTDj58uHQqCJ8J6j!2e10",
        "https://villa.example/maps/place/x",
    ],
)
def test_links_without_a_feature_id_are_not_places(link: str) -> None:
    assert parse_place_url(link) is None


def test_impossible_coordinates_are_ignored() -> None:
    ref = parse_place_url(
        f"https://www.google.com/maps/place/X/data=!4m5!3m4!1s{AURUM}!8m2!3d125.5!4d55.1"
    )
    assert ref is not None
    assert (ref.lat, ref.lng) == (None, None)


def test_the_canonical_place_link_round_trips() -> None:
    url = place_url(AURUM, "Villa Aurum | Palm Jumeirah", "en")
    assert url == (
        "https://www.google.com/maps/place/Villa+Aurum+%7C+Palm+Jumeirah"
        f"/data=!4m2!3m1!1s{AURUM}?hl=en"
    )
    ref = parse_place_url(url)
    assert ref is not None
    assert (ref.feature_id, ref.name) == (AURUM, "Villa Aurum | Palm Jumeirah")


def test_the_cid_is_the_second_half_of_the_feature_id_in_decimal() -> None:
    assert feature_id_to_cid(KAYU_RAJA) == "1504660208011047128"
    with pytest.raises(ValueError, match="feature id"):
        feature_id_to_cid("ChIJO24SwxNH0i0R2PAptnyg4RQ")


def test_the_search_link_encodes_the_whole_query_into_the_path() -> None:
    assert search_url("luxury villa in Palm Jumeirah, Dubai", "en") == (
        "https://www.google.com/maps/search/luxury%20villa%20in%20Palm%20Jumeirah%2C%20Dubai?hl=en"
    )
    assert "/search/B%26B%20caf%C3%A9%2Fbar?" in search_url("B&B café/bar", "fr")


def test_photo_urls_are_resized_to_the_large_variant() -> None:
    base = "https://lh3.googleusercontent.com/gps-cs-s/ANWiy9TBJ-xG2X_S0Yu85"
    assert large_photo_url(f"{base}=w203-h135-k-no") == f"{base}=w2400-h2400-k-no"
    assert large_photo_url(f"{base}=s1600") == f"{base}=w2400-h2400-k-no"
    assert large_photo_url(base) == f"{base}=w2400-h2400-k-no"
    # Photosphere crops carry decimal view parameters: the whole suffix is replaced, not
    # extended (the image server answers a doubled suffix with HTTP 400).
    assert (
        large_photo_url(f"{base}=w211-h120-k-no-pi-0.11254019-ya274.73083-ro0-fo100")
        == f"{base}=w2400-h2400-k-no"
    )


# ---------------------------------------------------------------- search responses


def test_a_result_list_response_yields_every_place_in_list_order() -> None:
    places = parse_payload(fixture("search_palm_jumeirah.txt"))
    assert [place.feature_id for place in places] == [
        EXOTIC,
        PALM_VILLAS,
        ULTRA_LUXURY,
        CHEVAL,
        AURUM,
    ]


def test_a_listed_business_carries_website_phone_address_and_position() -> None:
    place = by_id(parse_payload(fixture("search_palm_jumeirah.txt")))[EXOTIC]
    assert place.name == "Exotic Luxury Holiday Homes Rental LLC"
    assert place.website == "https://exoticluxuryholidayhomes.com/"
    assert place.phone == "+971 58 555 0101"
    assert place.address == "44GJ+6R - Nakhlat Jumeira - Dubai - United Arab Emirates"
    assert (place.city, place.region, place.country_code) == ("Dubai", "Dubai", "AE")
    assert place.lat == pytest.approx(25.1255938)
    assert place.lng == pytest.approx(55.1319725)
    assert (place.rating, place.review_count) == (4.1, 49)
    assert place.categories == ("Holiday home", "Lodging", "Serviced accommodation")


def test_places_without_website_or_phone_report_none_not_a_guess() -> None:
    places = by_id(parse_payload(fixture("search_palm_jumeirah.txt")))
    assert (places[PALM_VILLAS].website, places[PALM_VILLAS].phone) == (None, None)
    assert places[AURUM].website is None
    assert places[AURUM].phone == "+971 50 555 0103"
    # An imported vacation rental nobody reviewed on Google.
    assert (places[ULTRA_LUXURY].rating, places[ULTRA_LUXURY].review_count) == (None, None)


def test_a_booking_channel_link_is_passed_through_without_its_tracking_parameters() -> None:
    website = by_id(parse_payload(fixture("search_palm_jumeirah.txt")))[ULTRA_LUXURY].website
    assert website == (
        "https://www.booking.com/hotel/ae/ultra-luxury-6br-palm-villa-private-pool-amp-beach"
        ".en-gb.html?aid=2068758&label=seogooglelocal-link-imagesaow-hotel-13142748_grp-0"
        "_gendate-20261108"
    )


def test_response_photos_are_large_unique_and_exclude_videos() -> None:
    place = by_id(parse_payload(fixture("search_palm_jumeirah.txt")))[EXOTIC]
    # The response lists the header photo three times (three sizes) and one video poster.
    assert len(place.photos) == 3
    assert len(set(place.photos)) == 3
    for url in place.photos:
        assert url.startswith("https://lh3.googleusercontent.com/")
        assert url.endswith("=w2400-h2400-k-no")


def test_a_european_response_has_comma_addresses_and_local_place_names() -> None:
    ace, ventus, rocks = parse_payload(fixture("search_mykonos.txt"))
    assert ace.address == "Skardana 0, Mikonos 846 00, Greece"
    assert (ace.city, ace.region, ace.country_code) == ("Mykonos", None, "GR")
    assert ace.website == "https://www.theacevip.com/"  # utm_source/medium/campaign removed
    assert ace.phone == "+30 694 555 0105"
    assert (ventus.website, ventus.phone) == (None, "+30 693 555 0106")
    assert rocks.city == "Καλαφάτη"
    assert rocks.rating == 4.5


def test_a_search_that_landed_on_one_place_is_read_from_its_own_container() -> None:
    (place,) = parse_payload(fixture("search_single_place.txt"))
    assert place.feature_id == KAYU_RAJA
    assert place.name == "Villa Kayu Raja"
    # Shown as "(0361) 5550104" to visitors in Indonesia; the international form is kept.
    assert place.phone == "+62 361 5550104"
    assert place.website == "https://villakayuraja.com/"
    assert (place.city, place.region, place.country_code) == ("Badung Regency", "Bali", "ID")
    assert (place.rating, place.review_count) == (4.7, 2912)
    assert (place.lat, place.lng) == (-8.6766874, 115.1588431)


def test_a_us_place_has_city_state_and_country() -> None:
    (place,) = parse_payload(fixture("search_single_place_us.txt"))
    assert place.name == "The Villa Casa Casuarina At The Former Versace Mansion"
    assert place.address == "1116 Ocean Dr, Miami Beach, FL 33139, United States"
    assert (place.city, place.region, place.country_code) == ("Miami Beach", "Florida", "US")
    assert place.phone == "+1 786-555-0108"
    assert place.website == "http://www.vmmiamibeach.com/"


def test_a_photosphere_among_the_photos_is_left_out() -> None:
    capture = fixture("search_single_place_us.txt")
    # The place's first media entry is a user photosphere (2:1 panorama with view parameters).
    assert "-k-no-pi-" in capture
    (place,) = parse_payload(capture)
    assert len(place.photos) == 2
    assert not any("-pi-" in url or "-ya" in url.rsplit("=", 1)[1] for url in place.photos)


@pytest.mark.parametrize(
    "name",
    [
        "search_palm_jumeirah.txt",
        "search_mykonos.txt",
        "search_single_place.txt",
        "search_single_place_us.txt",
        "place_villa_aurum.txt",
    ],
)
def test_every_response_photo_has_exactly_one_size_suffix(name: str) -> None:
    photos = [url for place in parse_payload(fixture(name)) for url in place.photos]
    assert photos
    for url in photos:
        assert url.count("=") == 1
        assert url.endswith("=w2400-h2400-k-no")


def test_a_place_response_holds_the_one_place() -> None:
    (place,) = parse_payload(fixture("place_villa_aurum.txt"))
    assert place.feature_id == AURUM
    assert place.name == "Villa Aurum | Palm Jumeirah"
    assert place.phone == "+971 50 555 0103"
    assert place.categories == ("Housing development",)
    assert len(place.photos) == 4


def test_a_response_without_places_is_empty_and_garbage_is_an_error() -> None:
    assert parse_payload(')]}\'\n[["nowhere at all"],null,[1,2,[3]]]') == []
    with pytest.raises(SourceError, match="not JSON"):
        parse_payload("<!doctype html><title>Sorry</title>")


# ---------------------------------------------------------------- result cards


def test_result_cards_list_each_place_once_in_display_order() -> None:
    cards = parse_search_cards(fixture("feed_palm_jumeirah.html"))
    # The feed shows the Maison Privee card twice.
    assert [card.feature_id for card in cards] == [
        EXOTIC,
        PALM_VILLAS,
        ULTRA_LUXURY,
        CHEVAL,
        AURUM,
        MAISON_PRIVEE,
    ]
    assert cards[2].name == "Ultra-Luxury 6BR Palm Villa - Private Pool & Beach"
    assert cards[5].name == "Maison Privee - Prvt Pool & Beach in Luxury Palm Jumeirah Villa"


def test_a_card_shows_pin_rating_and_website_but_no_address() -> None:
    cards = by_id(parse_search_cards(fixture("feed_palm_jumeirah.html")))
    exotic = cards[EXOTIC]
    assert (exotic.lat, exotic.lng) == (25.1255938, 55.1319725)
    assert (exotic.rating, exotic.review_count) == (4.1, 49)
    assert exotic.website == "https://exoticluxuryholidayhomes.com/"
    assert exotic.address is None
    assert (cards[CHEVAL].rating, cards[CHEVAL].review_count) == (4.9, 912)
    assert cards[PALM_VILLAS].website is None
    assert (cards[MAISON_PRIVEE].rating, cards[MAISON_PRIVEE].review_count) == (None, None)
    assert cards[MAISON_PRIVEE].website == "https://www.decolar.com/hoteis/h-4443277"


def test_markup_without_place_links_has_no_cards() -> None:
    assert parse_search_cards('<div role="feed"><a href="https://villa.example/">x</a></div>') == []


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("4.1 stars 49 Reviews", (4.1, 49)),
        ("4.8 stars 8,229 Reviews", (4.8, 8229)),
        ("4,8 étoiles 1\u202f845 avis", (4.8, 1845)),
        ("5.0 stars 2 Reviews", (5.0, 2)),
        ("4.9 stars ", (4.9, None)),
        ("Wheelchair accessible entrance", (None, None)),
        ("", (None, None)),
    ],
)
def test_rating_labels_are_read_by_their_numbers(
    label: str, expected: tuple[float | None, int | None]
) -> None:
    assert parse_rating_label(label) == expected


# ---------------------------------------------------------------- listings


def test_card_and_response_merge_into_a_normalized_listing() -> None:
    cards = by_id(parse_search_cards(fixture("feed_palm_jumeirah.html")))
    records = by_id(parse_payload(fixture("search_palm_jumeirah.txt")))
    listing = to_listing(merge_places(records[CHEVAL], cards[CHEVAL]), "en")
    assert listing.lead_id == f"google_maps:{CHEVAL}"
    assert listing.url == (
        f"https://www.google.com/maps/place/Cheval+Maison+-+The+Palm+Dubai/data=!4m2!3m1!1s{CHEVAL}"
        "?hl=en"
    )
    assert listing.name == "Cheval Maison - The Palm Dubai"
    assert listing.property_type == "hotel"
    assert listing.review_score == 9.8  # 4.9 of 5
    assert listing.review_count == 912
    assert listing.country_code == "AE"
    assert listing.phone == "+971 4 555 0102"
    assert listing.website == "https://www.chevalcollection.com/cheval-maison-the-palm/"
    assert listing.photos and all(photo.caption is None for photo in listing.photos)
    assert listing.detail_fetched is False


def test_the_first_capture_wins_field_by_field() -> None:
    record = PlaceData(name="Villa Luna", feature_id="0x1:0x2", phone="+30 1", lat=37.4455)
    card = PlaceData(
        name="Villa Luna - Mykonos", lat=37.4, lng=25.3, website="https://luna.example/"
    )
    merged = merge_places(record, card)
    assert merged == PlaceData(
        name="Villa Luna",
        feature_id="0x1:0x2",
        phone="+30 1",
        lat=37.4455,
        lng=25.3,
        website="https://luna.example/",
    )


def test_the_property_type_comes_from_the_categories_then_from_the_name() -> None:
    records = by_id(parse_payload(fixture("search_palm_jumeirah.txt")))
    types = {key: to_listing(place, "en").property_type for key, place in records.items()}
    assert types == {
        EXOTIC: "house",  # "Holiday home"
        PALM_VILLAS: "villa",
        ULTRA_LUXURY: "villa",  # categories "Lodging", "Vacation rental": the name decides
        CHEVAL: "hotel",
        AURUM: "villa",  # category "Housing development"
    }
    plain = PlaceData(name="Casa Azul", feature_id="0x1:0x2", categories=("Lodging",))
    assert to_listing(plain, "en").property_type is None


def test_the_country_is_read_from_the_address_when_no_code_came_with_it() -> None:
    gulf = PlaceData(
        name="Villa Aurum",
        feature_id=AURUM,
        address="444C+3FJ Frond M - Nakhlat Jumeira - Dubai - United Arab Emirates",
    )
    assert to_listing(gulf, "en").country_code == "AE"
    greek = replace(gulf, address="Skardana 0, Mikonos 846 00, Greece")
    assert to_listing(greek, "en").country_code == "GR"
    local = replace(gulf, address="Jl. Petitenget No.18, Seminyak, Bali 80361")
    assert to_listing(local, "en").country_code is None


def test_a_place_without_feature_id_cannot_become_a_listing() -> None:
    with pytest.raises(SourceError, match="feature id"):
        to_listing(PlaceData(name="Villa Luna"), "en")


def test_an_out_of_range_rating_gives_no_score() -> None:
    place = PlaceData(name="Villa Luna", feature_id="0x1:0x2", rating=4.25, review_count=8)
    assert to_listing(place, "en").review_score == 8.5
    assert to_listing(replace(place, rating=47.0), "en").review_score is None


# ---------------------------------------------------------------- place panels


def test_a_business_panel_is_read_by_its_rows() -> None:
    panel = parse_place_panel(fixture("panel_villa_aurum.html"))
    assert panel is not None
    assert panel.name == "Villa Aurum | Palm Jumeirah"
    assert panel.address == "444C+3FJ Frond M - Nakhlat Jumeira - Dubai - United Arab Emirates"
    assert panel.phone == "+971 50 555 0103"
    assert panel.website is None  # the panel has no website row
    assert panel.categories == ("Housing development",)
    assert (panel.rating, panel.review_count) == (4.4, 16)


def test_a_hotel_panel_gives_website_national_phone_and_only_its_own_photo() -> None:
    panel = parse_place_panel(fixture("panel_villa_kayu_raja.html"))
    assert panel is not None
    assert panel.name == "Villa Kayu Raja"
    assert panel.website == "https://villakayuraja.com/"
    assert panel.phone == "(0361) 5550104"
    assert panel.address == (
        "Kerobokan, Jl. Lebak Sari Jl. Petitenget No.18, Seminyak, Kec. Kuta, Kabupaten Badung, "
        "Bali 80361"
    )
    assert (panel.rating, panel.review_count) == (4.7, 2912)
    # The panel also shows seven "similar hotels", each with a photo and a rating.
    assert len(panel.photos) == 1
    assert panel.photos[0].endswith("=w2400-h2400-k-no")


def test_a_panel_without_header_photo_does_not_borrow_a_reviewer_avatar() -> None:
    panel = parse_place_panel(
        '<div role="main" aria-label="Casa Azul"><h1>Casa Azul</h1>'
        '<button aria-label="Photo of a reviewer">'
        '<img src="https://lh3.googleusercontent.com/a-/ALV-xyz=w36-h36-p-rp-mo-br100"></button>'
        '<a data-item-id="authority" href="/url?q=https://casa-azul.example/%3Futm_source%3Dg">'
        "casa-azul.example</a>"
        '<span role="img" aria-label="5 stars, 12 reviews"></span></div>'
    )
    assert panel is not None
    assert panel.photos == ()
    assert panel.website == "https://casa-azul.example/"
    # The only rating label is a histogram row, not the header's rating.
    assert (panel.rating, panel.review_count) == (None, None)


def test_markup_without_a_place_heading_is_not_a_panel() -> None:
    assert parse_place_panel('<div role="main"><div>Results</div></div>') is None


def test_gallery_photos_skip_videos_and_respect_the_limit() -> None:
    gallery = fixture("gallery_villa_kayu_raja.html")
    photos = parse_gallery_photos(gallery)
    # Ten tiles, two of them videos.
    assert len(photos) == 8
    assert len(set(photos)) == 8
    for url in photos:
        assert url.startswith("https://lh3.googleusercontent.com/")
        assert url.endswith("=w2400-h2400-k-no")
    assert parse_gallery_photos(gallery, limit=3) == photos[:3]
    assert parse_gallery_photos("<div>no gallery here</div>") == []


# ---------------------------------------------------------------- completing a listing


def _found_listing() -> Listing:
    return Listing(
        source="google_maps",
        source_id=AURUM,
        url=place_url(AURUM, "Villa Aurum | Palm Jumeirah", "en"),
        name="Villa Aurum | Palm Jumeirah",
        phone="+971 4 000 0000",
        photos=[Photo(url="https://lh3.googleusercontent.com/grass-cs/old=w2400-h2400-k-no")],
    )


def test_detail_fills_what_is_empty_and_keeps_what_is_known() -> None:
    (record,) = parse_payload(fixture("place_villa_aurum.txt"))
    panel = parse_place_panel(fixture("panel_villa_aurum.html"))
    assert panel is not None
    gallery = [
        f"https://lh3.googleusercontent.com/gps-cs-s/p{n}=w2400-h2400-k-no" for n in range(14)
    ]
    done = complete_listing(_found_listing(), merge_places(record, panel), gallery)
    assert done.detail_fetched is True
    assert done.phone == "+971 4 000 0000"  # already known: not overwritten
    assert done.address == "444C+3FJ Frond M - Nakhlat Jumeira - Dubai - United Arab Emirates"
    assert done.country_code == "AE"
    assert done.review_score == 8.8
    assert done.website is None  # the place has none: still none, nothing invented
    assert [photo.url for photo in done.photos] == gallery[:MAX_DETAIL_PHOTOS]
    assert all(photo.caption is None for photo in done.photos)
    assert done.source_id == AURUM and done.name == "Villa Aurum | Palm Jumeirah"


def test_detail_without_a_gallery_keeps_the_photos_it_has_or_takes_the_place_photos() -> None:
    (record,) = parse_payload(fixture("place_villa_aurum.txt"))
    kept = complete_listing(_found_listing(), record, [])
    assert [photo.url for photo in kept.photos] == [
        "https://lh3.googleusercontent.com/grass-cs/old=w2400-h2400-k-no"
    ]
    bare = _found_listing().model_copy(update={"photos": []})
    taken = complete_listing(bare, record, [])
    assert [photo.url for photo in taken.photos] == list(record.photos)
    assert taken.detail_fetched is True


# ---------------------------------------------------------------- name matching


def test_generic_words_and_the_searched_area_are_not_evidence() -> None:
    assert name_tokens("The Villa Kayu Raja Resort & Spa") == ["kayu", "raja"]
    assert name_tokens("Villa Kayu Raja Seminyak", ignore="Seminyak, Bali") == ["kayu", "raja"]
    assert name_tokens("Château Élan Hôtel") == ["chateau", "elan"]
    assert name_tokens("Luxury Villas and Suites by the Hotel") == []


@pytest.mark.parametrize(
    ("wanted", "found"),
    [
        ("Villa Kayu Raja", "Villa Kayu Raja Seminyak"),
        ("Villa Kayu Raja", "Kayu Raja Villa & Spa"),
        ("Villa Kayu Raja", "VILLA KAYU RAJA"),
        ("Villa Casa Casuarina", "The Villa Casa Casuarina At The Former Versace Mansion"),
        ("Villa Kayu Raja Seminyak by Premier Hospitality", "Villa Kayu Raja"),
        ("Kayumanis Ubud", "Kayu Manis Ubud Private Villa"),
        ("Hôtel Les Roches Rouges", "Les Roches Rouges"),
        ("The Villa", "The Villa"),
    ],
)
def test_names_of_the_same_property_match(wanted: str, found: str) -> None:
    assert names_match(wanted, found)


@pytest.mark.parametrize(
    ("wanted", "found"),
    [
        ("Villa Kayu Raja", "Villa Kayu Merah"),  # one shared word, one different each
        ("Villa Kayu", "Villa Kayu Merah"),  # a single word is not enough once anything differs
        ("Villa 124", "Villa 125"),
        ("The Villa", "Villa Hotel"),  # generic words only
        ("Luxury Villa Resort", "The Luxury Hotel & Spa"),
        ("Villa Zyxqvorth Quellimar", "Villa Luxe"),
        ("Kayu Raja", "Kayu Raja Beach Club Restaurant Bar Lounge"),  # five extra words
    ],
)
def test_names_of_different_properties_do_not_match(wanted: str, found: str) -> None:
    assert not names_match(wanted, found)


def test_the_area_searched_in_does_not_count_for_or_against_a_match() -> None:
    assert name_similarity("Villa Mandra", "Villa Mandra Mykonos") == 0.5
    assert name_similarity("Villa Mandra", "Villa Mandra Mykonos", near="Mykonos, Greece") == 1.0
    # Two different villas that share nothing but the place they are in.
    assert name_similarity("Villa Luna Mykonos", "Villa Sol Mykonos", near="Mykonos") == 0.0
    assert name_similarity("Villa Luna Mykonos", "Villa Sol Mykonos") == 0.0


def test_similarity_falls_as_the_longer_name_adds_words() -> None:
    scores = [
        name_similarity("Villa Kayu Raja", found)
        for found in (
            "Kayu Raja Villa",
            "Villa Kayu Raja Seminyak",
            "Villa Kayu Raja Seminyak Petitenget",
            "Villa Kayu Raja Seminyak Petitenget Beach",
            "Villa Kayu Raja Seminyak Petitenget Beach Club",
        )
    ]
    assert scores == sorted(scores, reverse=True)
    assert scores[0] == 1.0
    assert scores[3] >= MATCH_THRESHOLD > scores[4]


def test_the_best_matching_candidate_is_chosen_and_ties_go_to_the_higher_rank() -> None:
    candidates = [
        PlaceData(name="Villa Kayu Merah", feature_id="0x1:0x1"),
        PlaceData(name="Villa Kayu Raja Seminyak Petitenget", feature_id="0x1:0x2"),
        PlaceData(name="Kayu Raja Villa & Spa", feature_id="0x1:0x3"),
        PlaceData(name="Villa Kayu Raja", feature_id="0x1:0x4"),
    ]
    best = best_match("Villa Kayu Raja", candidates)
    assert best is not None and best.feature_id == "0x1:0x3"
    assert best_match("Villa Zyxqvorth Quellimar", candidates) is None
    assert best_match("Villa Kayu Raja", []) is None


def test_live_result_names_do_not_match_an_invented_property() -> None:
    cards = parse_search_cards(fixture("feed_palm_jumeirah.html"))
    assert best_match("Villa Zyxqvorth Quellimar", cards, near="Palm Jumeirah, Dubai") is None
    found = best_match("Cheval Maison The Palm", cards, near="Palm Jumeirah, Dubai")
    assert found is not None and found.feature_id == CHEVAL


def test_the_source_can_look_places_up() -> None:
    assert isinstance(GoogleMapsSource(), PlaceFinder)
    assert GoogleMapsSource.name == "google_maps"
