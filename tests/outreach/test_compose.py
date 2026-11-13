from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import pytest

from staylens.config import AppConfig
from staylens.errors import ComplianceError
from staylens.outreach.compose import (
    CHAT_LIMIT_CHARS,
    CHAT_OPT_IN,
    SUBJECT_MAX_CHARS,
    OutreachCopy,
    compose_chat,
    compose_email,
    default_opening,
    default_subject,
    listing_facts,
    short_name,
    validate_copy,
)
from staylens.schemas.leads import Contact, LeadRecord

POSTAL = "Jl. Raya Seminyak 21, Kuta, Bali 80361, Indonesia"
PREVIEW_URL = "https://view.lumenstay.example/q3Zk9vTt1xYb/"

CONTACT = Contact(email="reservations@villa-amara.example", kind="generic")
GOOD = {
    "subject": "A walk through Villa Amara, made from its photos",
    "opening": (
        "The pool terrace and the open living room of Villa Amara are what caught our eye "
        "in the listing. We wondered how they would look as one continuous walk."
    ),
}


@pytest.fixture
def lead(make_lead: Callable[..., LeadRecord]) -> LeadRecord:
    return make_lead(
        name="Villa Amara - 5BR Beachfront Pool Villa",
        source="booking",
        city="Dubai",
        country="AE",
        property_type="villa",
        description="A beachfront villa with a pool terrace and an open living room.",
        amenities=["Private pool", "Sea view"],
        host_name="Maria",
    )


def assert_obligations(text: str) -> None:
    """What every email body must carry, whoever wrote the opening."""
    footer = text.split("\n---\n", 1)[1]
    assert "Rian Dewanto, Lumen Stay Studio" in footer
    assert POSTAL in footer
    assert "reservations@villa-amara.example is published" in footer
    assert 'reply with "unsubscribe"' in footer
    assert "mailto:hello@lumenstay.example?subject=unsubscribe" in footer
    assert "remove it" in footer
    body = text.split("\n---\n", 1)[0]
    assert "I'm Rian Dewanto from Lumen Stay Studio" in body
    assert "look-around film and a walk-through tour of Villa Amara" in body
    assert f"\n{PREVIEW_URL}\n" in body
    assert "- Overview video ($200): A 30-45 second look-around film" in body
    assert "- Virtual tour ($300): A walk-through tour on its own web address" in body
    assert "I won't follow up" in body


def test_deterministic_email_carries_identity_offers_link_and_footer(
    lead: LeadRecord, cfg: AppConfig
) -> None:
    draft = compose_email(lead, CONTACT, PREVIEW_URL, cfg, None)
    assert draft.subject == "A look-around film and walk-through tour of Villa Amara"
    assert_obligations(draft.text)
    assert "We came across Villa Amara in Dubai on Booking.com" in draft.text
    assert draft.headers == {
        "List-Unsubscribe": "<mailto:hello@lumenstay.example?subject=unsubscribe>"
    }


def test_unsubscribe_falls_back_to_the_from_address(
    lead: LeadRecord, make_cfg: Callable[..., AppConfig]
) -> None:
    draft = compose_email(lead, CONTACT, PREVIEW_URL, make_cfg(sender={"reply_to": ""}), None)
    assert (
        draft.headers["List-Unsubscribe"] == "<mailto:rian@lumenstay.example?subject=unsubscribe>"
    )
    assert "mailto:rian@lumenstay.example?subject=unsubscribe" in draft.text


def test_offer_prices_and_names_come_from_the_configuration(
    lead: LeadRecord, make_cfg: Callable[..., AppConfig]
) -> None:
    cfg = make_cfg(
        offers={
            "video": {"name": "Film", "price": 149.5, "currency": "EUR", "blurb": "Short film."},
            "tour": {"name": "Tour", "price": 1200, "blurb": ""},
        }
    )
    text = compose_email(lead, CONTACT, PREVIEW_URL, cfg, None).text
    assert "- Film (149.50 EUR): Short film.\n" in text
    assert "- Tour ($1,200)\n" in text


def test_html_part_mirrors_the_text_and_loads_nothing_but_the_poster(
    lead: LeadRecord, cfg: AppConfig
) -> None:
    draft = compose_email(lead, CONTACT, PREVIEW_URL, cfg, None)
    html = draft.html
    assert html is not None
    assert f'<a href="{PREVIEW_URL}"><img src="{PREVIEW_URL}poster.jpg"' in html
    assert html.count("<img") == 1
    assert set(re.findall(r'(?:src|href)="([^"]+)"', html)) == {
        PREVIEW_URL,
        f"{PREVIEW_URL}poster.jpg",
        "mailto:hello@lumenstay.example?subject=unsubscribe",
    }
    for forbidden in ("<script", "<link", "@import", "@font-face", "url(", "<iframe", "<form"):
        assert forbidden not in html
    for piece in (POSTAL, "Overview video ($200)", "Virtual tour ($300)", "unsubscribe"):
        assert piece in html


def test_html_escapes_listing_text(make_lead: Callable[..., LeadRecord], cfg: AppConfig) -> None:
    lead = make_lead(name="Casa <b>Sol</b> & Mar")
    html = compose_email(lead, CONTACT, PREVIEW_URL, cfg, None).html
    assert html is not None
    assert "<b>Sol</b>" not in html
    assert "Casa &lt;b&gt;Sol&lt;/b&gt; &amp; Mar" in html


def test_no_html_part_when_disabled(lead: LeadRecord, make_cfg: Callable[..., AppConfig]) -> None:
    draft = compose_email(lead, CONTACT, PREVIEW_URL, make_cfg(outreach={"html": False}), None)
    assert draft.html is None
    assert_obligations(draft.text)


def test_nothing_is_composed_without_a_complete_sender_identity(
    lead: LeadRecord, make_cfg: Callable[..., AppConfig]
) -> None:
    cfg = make_cfg(sender={"postal_address": " "})
    with pytest.raises(ComplianceError, match=r"sender\.postal_address"):
        compose_email(lead, CONTACT, PREVIEW_URL, cfg, None)
    with pytest.raises(ComplianceError, match=r"sender\.postal_address"):
        compose_chat(lead, PREVIEW_URL, cfg)


def test_long_property_names_keep_the_subject_within_its_limit(
    make_lead: Callable[..., LeadRecord],
) -> None:
    long_name = "The Grand Residence of the Seven Palms and Whispering Dunes at Al Marjan Island"
    for name in ("Villa Amara", "Villa " + "Amara " * 8, long_name):
        subject = default_subject(listing_facts(make_lead(name=name).listing))
        assert len(subject) <= SUBJECT_MAX_CHARS
        assert subject.startswith("A ")


def test_short_name_drops_the_sales_line_but_keeps_real_names() -> None:
    assert short_name("Villa Amara - 5BR Beachfront Pool Villa") == "Villa Amara"
    assert short_name("Casa Sol | Sea view") == "Casa Sol"
    assert short_name("Beach-front Loft") == "Beach-front Loft"
    assert short_name("A, the villa") == "A, the villa"


# ---------------------------------------------------------------- the LLM path


def test_valid_model_copy_is_used_and_the_obligations_stay(
    lead: LeadRecord, cfg: AppConfig, scripted_engine: Callable[..., Any]
) -> None:
    engine, backend = scripted_engine(GOOD)
    draft = compose_email(lead, CONTACT, PREVIEW_URL, cfg, engine)
    assert draft.subject == GOOD["subject"]
    assert GOOD["opening"] in draft.text
    assert draft.html is not None and GOOD["opening"] in draft.html
    assert_obligations(draft.text)
    assert len(backend.requests) == 1
    assert backend.requests[0].task == "outreach_copy"


def test_the_model_never_sees_prices_scores_host_or_recipient(
    make_lead: Callable[..., LeadRecord], cfg: AppConfig, scripted_engine: Callable[..., Any]
) -> None:
    lead = make_lead(
        name="Villa Amara",
        host_name="Maria Rossi",
        price_per_night=987.0,
        review_score=9.1,
        review_count=321,
    )
    engine, backend = scripted_engine(GOOD)
    compose_email(lead, Contact(email="maria.rossi@amara.example"), PREVIEW_URL, cfg, engine)
    sent = backend.requests[0].system + backend.requests[0].prompt
    for secret in ("987", "9.1", "321", "Maria", "Rossi", "amara.example", "$200", "$300"):
        assert secret not in sent


def test_invented_claims_are_rejected_and_the_standard_copy_is_used(
    lead: LeadRecord, cfg: AppConfig, scripted_engine: Callable[..., Any]
) -> None:
    invented = {
        "subject": "Re: Villa Amara bookings",
        "opening": (
            "Villa Amara is the best villa in Dubai and our film is guaranteed to bring 40% "
            "more bookings. Reply today to get it for only $99."
        ),
    }
    engine, backend = scripted_engine(invented)
    draft = compose_email(lead, CONTACT, PREVIEW_URL, cfg, engine)
    assert len(backend.requests) == 1 + cfg.reasoning.max_repair_attempts
    assert "Correction required" in backend.requests[-1].prompt
    assert draft.subject == "A look-around film and walk-through tour of Villa Amara"
    assert "guaranteed" not in draft.text and "$99" not in draft.text and "Re:" not in draft.text
    assert default_opening(listing_facts(lead.listing, CONTACT)) in draft.text
    assert_obligations(draft.text)


def test_a_corrected_answer_is_accepted_after_a_rejected_one(
    lead: LeadRecord, cfg: AppConfig, scripted_engine: Callable[..., Any]
) -> None:
    engine, backend = scripted_engine({**GOOD, "subject": "Fwd: Villa Amara"}, GOOD)
    draft = compose_email(lead, CONTACT, PREVIEW_URL, cfg, engine)
    assert len(backend.requests) == 2
    assert draft.subject == GOOD["subject"]


def test_an_exhausted_reasoning_budget_falls_back_to_the_standard_copy(
    lead: LeadRecord, cfg: AppConfig, scripted_engine: Callable[..., Any]
) -> None:
    engine, backend = scripted_engine(GOOD)
    engine.calls_made = cfg.reasoning.max_calls_per_run
    draft = compose_email(lead, CONTACT, PREVIEW_URL, cfg, engine)
    assert backend.requests == []
    assert draft.subject == "A look-around film and walk-through tour of Villa Amara"
    assert_obligations(draft.text)


def problems(lead: LeadRecord, contact: Contact = CONTACT, /, **changes: str) -> list[str]:
    copy = OutreachCopy.model_validate({**GOOD, **changes})
    return validate_copy(copy, listing_facts(lead.listing, contact))


def test_good_copy_and_the_standard_copy_both_pass_validation(lead: LeadRecord) -> None:
    assert problems(lead) == []
    facts = listing_facts(lead.listing, CONTACT)
    standard = OutreachCopy(subject=default_subject(facts), opening=default_opening(facts))
    assert validate_copy(standard, facts) == []


SECOND = " We wondered how the rooms would look as one continuous walk."


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"subject": "Re: Villa Amara"}, "reply or a forward"),
        ({"subject": "FWD: your villa, Villa Amara"}, "reply or a forward"),
        ({"subject": "Following up on Villa Amara"}, "fake-reply"),
        ({"subject": "Villa Amara: have a look!"}, "exclamation"),
        ({"subject": "Amara"}, "subject must be"),
        ({"subject": "Villa Amara " + "and its rooms " * 6}, "subject must be"),
        ({"opening": "We liked the place a lot." + SECOND}, "mention the property"),
        ({"opening": "Villa Amara looks good." + SECOND * 6}, "opening must be"),
        ({"opening": "Villa Amara has a pool terrace that caught our eye in the listing, and we "
          "wondered how it would look as one walk."}, "exactly two sentences"),
        ({"opening": "Villa Amara has a pool. It has a terrace. It has an open living room too, "
          "which we liked."}, "exactly two sentences"),
        ({"opening": "Villa Amara and its 12 rooms caught our eye in the listing." + SECOND},
         "number '12'"),
        ({"opening": "Villa Amara could earn back the €500 in a week, we think." + SECOND},
         "price or money"),
        ({"opening": "Villa Amara will get more bookings with a film, we are sure." + SECOND},
         "guarantee"),
        ({"opening": "Villa Amara is the most beautiful villa we have seen so far." + SECOND},
         "superlative 'most'"),
        ({"opening": "Villa Amara caught our eye, so have a look today before it is gone."
          + SECOND}, "urgency"),
        ({"opening": "Hi there, Villa Amara caught our eye in the listing this week." + SECOND},
         "greeting"),
        ({"opening": "Maria, the pool terrace of Villa Amara caught our eye in the listing."
          + SECOND}, "name a person: maria"),
        ({"opening": "Dear Mr. owner of Villa Amara, the pool terrace caught our eye." + SECOND},
         "personal title"),
        ({"opening": "Villa Amara caught our eye, see www.example.com for what we did." + SECOND},
         "a link"),
    ],
)  # fmt: skip
def test_validator_rejects(lead: LeadRecord, changes: dict[str, str], expected: str) -> None:
    found = problems(lead, **changes)
    assert any(expected in problem for problem in found), found


def test_a_first_name_guessed_from_the_mailbox_is_rejected(lead: LeadRecord) -> None:
    opening = "Sofia, the pool terrace of Villa Amara caught our eye in the listing." + SECOND
    named = Contact(email="sofia.keller@villa-amara.example", kind="named")
    assert any("sofia" in p for p in problems(lead, named, opening=opening))
    assert problems(lead, Contact(email="info@villa-amara.example"), opening=opening) == []


def test_words_from_the_listing_facts_are_not_claims(make_lead: Callable[..., LeadRecord]) -> None:
    lead = make_lead(
        name="Best Western Palm 2",
        description="An exclusive retreat with 3 pools.",
        source="booking",
    )
    opening = (
        "Best Western Palm 2 calls itself an exclusive retreat with 3 pools on Booking.com. "
        "We wondered how that would look as one continuous walk."
    )
    assert problems(lead, subject="A walk through Best Western Palm 2", opening=opening) == []


# ---------------------------------------------------------------- contact-form / inbox message


def urls_in(text: str) -> list[str]:
    return re.findall(r"https?://\S+|www\.\S+", text)


def test_chat_message_is_short_names_the_sender_and_links_only_the_preview(
    lead: LeadRecord, cfg: AppConfig
) -> None:
    message = compose_chat(lead, PREVIEW_URL, cfg)
    assert len(message) < CHAT_LIMIT_CHARS
    assert message.startswith("Hello Villa Amara team,")
    assert message.endswith(CHAT_OPT_IN)
    assert "I'm Rian Dewanto from Lumen Stay Studio." in message
    assert "($200)" in message and "($300)" in message
    assert urls_in(message) == [PREVIEW_URL]
    assert "@" not in message


def test_chat_message_sheds_offers_then_sender_before_the_opt_in(
    make_lead: Callable[..., LeadRecord], make_cfg: Callable[..., AppConfig]
) -> None:
    lead = make_lead(name="Villa Amara")
    url = "https://view.lumenstay.example/" + "t" * 200 + "/"

    wordy = make_cfg(offers={"video": {"name": "Overview video " + "x" * 120, "price": 200}})
    no_offers = compose_chat(lead, url, wordy)
    assert "$200" not in no_offers and "I'm Rian Dewanto" in no_offers

    long_company = make_cfg(sender={"company_name": "Lumen " * 30})
    no_sender = compose_chat(lead, url, long_company)
    assert "I'm Rian Dewanto" not in no_sender and "$200" not in no_sender

    for message in (no_offers, no_sender):
        assert len(message) < CHAT_LIMIT_CHARS
        assert message.endswith(CHAT_OPT_IN)
        assert urls_in(message) == [url]


@pytest.mark.parametrize("length", [120, 300, 430])
def test_chat_message_stays_under_the_cap_for_any_fitting_url(
    make_lead: Callable[..., LeadRecord], cfg: AppConfig, length: int
) -> None:
    lead = make_lead(name="The Grand Residence of the Seven Palms and Whispering Dunes")
    url = "https://v.example/" + "t" * (length - 19) + "/"
    message = compose_chat(lead, url, cfg)
    assert len(message) < CHAT_LIMIT_CHARS
    assert url in message and message.endswith(CHAT_OPT_IN)


def test_chat_message_refuses_a_url_that_cannot_fit(lead: LeadRecord, cfg: AppConfig) -> None:
    with pytest.raises(ComplianceError, match="too long"):
        compose_chat(lead, "https://v.example/" + "t" * 600, cfg)
