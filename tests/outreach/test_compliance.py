from __future__ import annotations

import pytest

from staylens.outreach.compliance import decide
from staylens.outreach.markets import MARKETS, market_for
from staylens.schemas.leads import Contact
from staylens.schemas.outreach import Market

GENERIC = Contact(email="info@villa.example", kind="generic")
NAMED = Contact(email="maria.rossi@villa.example", kind="named")
UNKNOWN = Contact(email="villa@villa.example", kind="unknown")


def market(code: str) -> Market:
    found = market_for(code)
    assert found is not None
    return found


def test_standard_market_allows_any_address() -> None:
    for contact in (GENERIC, NAMED, UNKNOWN):
        decision = decide(market("US"), contact, "unknown", {})
        assert decision.can_email
        assert decision.market_code == "US" and decision.level == "standard"
    assert "the United States" in decision.reason


@pytest.mark.parametrize(("contact", "allowed"), [(GENERIC, True), (UNKNOWN, True), (NAMED, False)])
def test_caution_market_allows_company_addresses_but_not_named_ones(
    contact: Contact, allowed: bool
) -> None:
    decision = decide(market("AE"), contact, "unknown", {})
    assert decision.can_email is allowed
    assert decision.level == "caution"
    assert "the United Arab Emirates" in decision.reason


def test_caution_market_tells_the_reviewer_to_check_an_address_of_unknown_kind() -> None:
    assert "confirm" in decide(market("QA"), UNKNOWN, "unknown", {}).reason
    assert "confirm" not in decide(market("QA"), GENERIC, "unknown", {}).reason


def test_consent_market_refuses_and_points_to_the_other_channels() -> None:
    decision = decide(market("SA"), GENERIC, "unknown", {})
    assert not decision.can_email
    assert decision.level == "consent"
    assert decision.reason.startswith("Saudi Arabia usually requires prior consent")
    for channel in ("contact form", "listing platform's inbox", "phone call"):
        assert channel in decision.reason


def test_every_consent_market_refuses_cold_email() -> None:
    for item in MARKETS:
        if item.compliance == "consent":
            assert not decide(item, GENERIC, "unknown", {}).can_email, item.code


def test_unknown_market_is_treated_as_caution() -> None:
    generic = decide(None, GENERIC, "unknown", {})
    assert generic.can_email
    assert (generic.market_code, generic.level) == ("XX", "caution")
    assert generic.reason.startswith("The country is unknown, so keep the email relevant")
    assert not decide(None, NAMED, "unknown", {}).can_email


@pytest.mark.parametrize("code", ["US", "AE", "SA", None])
def test_a_recorded_opt_out_blocks_everywhere(code: str | None) -> None:
    decision = decide(market(code) if code else None, GENERIC, "declined", {"SA": "standard"})
    assert not decision.can_email
    assert "opted out" in decision.reason


@pytest.mark.parametrize("code", ["US", "AE", "SA", None])
def test_a_recorded_opt_in_allows_everywhere_even_named_addresses(code: str | None) -> None:
    decision = decide(market(code) if code else None, NAMED, "granted", {"US": "consent"})
    assert decision.can_email
    assert "agreed" in decision.reason


def test_override_can_loosen_a_market_and_says_so() -> None:
    decision = decide(market("SA"), GENERIC, "unknown", {"sa": "caution"})
    assert decision.can_email
    assert decision.level == "caution"
    assert "market_overrides" in decision.reason and "market_overrides" in decision.note
    assert not decide(market("SA"), NAMED, "unknown", {"SA": "caution"}).can_email


def test_override_can_tighten_a_market_and_says_so() -> None:
    decision = decide(market("US"), GENERIC, "unknown", {"US": "consent"})
    assert not decision.can_email
    assert decision.level == "consent"
    assert "market_overrides" in decision.reason


def test_override_for_another_market_or_equal_to_the_default_changes_nothing() -> None:
    plain = decide(market("AE"), GENERIC, "unknown", {})
    assert decide(market("AE"), GENERIC, "unknown", {"SA": "standard"}) == plain
    assert decide(market("AE"), GENERIC, "unknown", {"AE": "caution"}) == plain


def test_override_of_the_international_fallback_applies_to_unknown_markets() -> None:
    decision = decide(None, GENERIC, "unknown", {"XX": "consent"})
    assert not decision.can_email
    assert "market_overrides" in decision.reason
