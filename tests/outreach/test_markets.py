from __future__ import annotations

from zoneinfo import ZoneInfo

import pytest

from staylens.outreach.markets import (
    INTERNATIONAL,
    MARKETS,
    infer_country_from_host,
    market_for,
    resolve_market,
)


@pytest.mark.parametrize(
    ("host", "code"),
    [
        ("villa.co.uk", "GB"),
        ("www.stays.com.au", "AU"),
        ("example.de", "DE"),
        ("Example.SA.", "SA"),
        ("resort.com.qa", "QA"),
        ("uk", "GB"),
        ("villa.com", None),
        ("stays.io", None),
        ("notuk", None),
        ("mysa", None),
        ("", None),
        (None, None),
    ],
)
def test_country_is_inferred_from_the_longest_tld_suffix(
    host: str | None, code: str | None
) -> None:
    assert infer_country_from_host(host) == code


def test_gulf_markets_carry_the_agreed_levels() -> None:
    levels = {code: market_for(code).compliance for code in ("AE", "SA", "QA", "KW", "BH", "OM")}  # type: ignore[union-attr]
    assert levels == {
        "AE": "caution",
        "SA": "consent",
        "QA": "caution",
        "KW": "caution",
        "BH": "caution",
        "OM": "caution",
    }


def test_reference_levels_are_ported() -> None:
    assert {m.code for m in MARKETS if m.compliance == "standard"} == {"US", "FR"}
    consent = {m.code for m in MARKETS if m.compliance == "consent"}
    assert {"DE", "AT", "CH", "ES", "IT", "GR", "DK", "LV", "LT", "PL", "BG", "SA"} <= consent
    assert len({m.code for m in MARKETS}) == len(MARKETS)


def test_every_market_has_a_real_time_zone_and_a_note() -> None:
    for market in (*MARKETS, INTERNATIONAL):
        ZoneInfo(market.time_zone)
        assert market.compliance_note.endswith(".")


def test_market_lookup_is_case_and_space_tolerant() -> None:
    assert market_for(" ae ") is market_for("AE")
    assert market_for("ZZ") is None
    assert market_for(None) is None


def test_the_property_country_wins_over_host_tlds() -> None:
    market = resolve_market("AE", "managers.de", "villa.co.uk")
    assert market is not None and market.code == "AE"


def test_hosts_are_consulted_in_order_when_the_country_is_missing_or_unlisted() -> None:
    first = resolve_market(None, "gmail.com", "villa.co.uk", "other.de")
    assert first is not None and first.code == "GB"
    unlisted = resolve_market("BR", "villa.es")
    assert unlisted is not None and unlisted.code == "ES"


def test_an_unknown_place_resolves_to_no_market() -> None:
    assert resolve_market("BR", "gmail.com", None) is None
    assert resolve_market(None) is None


def test_asian_holiday_markets_keep_the_default_level_but_have_their_own_clock() -> None:
    bali = resolve_market("ID", "gmail.com")
    assert bali is not None
    assert (bali.compliance, bali.time_zone) == ("caution", "Asia/Jakarta")
    assert bali.compliance_note != INTERNATIONAL.compliance_note
    assert infer_country_from_host("villa.co.id") == "ID"
    opt_in = {code: market_for(code).compliance for code in ("JP", "KR", "CN", "VN")}  # type: ignore[union-attr]
    assert set(opt_in.values()) == {"consent"}
