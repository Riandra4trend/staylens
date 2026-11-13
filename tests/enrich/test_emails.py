"""Extraction, classification and ranking of addresses found in page markup."""

from __future__ import annotations

from pathlib import Path

import pytest

from staylens.enrich.emails import (
    UNSUITABLE_SCORE,
    classify_email,
    decode_cloudflare_email,
    extract_emails,
    is_consumer_mail_domain,
    score_email,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "enrich"
OWN = {"villa-sunset.com"}


def test_mailto_with_encoded_at_and_query() -> None:
    html = (
        '<a href="mailto:stay%40villa-sunset.com?subject=Hello%20there&cc=x">Mail</a>'
        '<a href="MAILTO:Info@Villa-Sunset.com">Mail</a>'
        '<a href="mailto:%20gm@villa-sunset.com">Mail</a>'
    )
    assert extract_emails(html) == {
        "stay@villa-sunset.com",
        "info@villa-sunset.com",
        "gm@villa-sunset.com",
    }


def test_plain_text_entities_and_json_escapes() -> None:
    html = (
        "<p>Write to booking&#64;villa-sunset.com.</p>"
        "<p>&#104;ello&commat;villa-sunset.com</p>"
        '<script type="application/ld+json">{"email":"owner\\u0040villa-sunset.com"}</script>'
    )
    assert extract_emails(html) == {
        "booking@villa-sunset.com",
        "hello@villa-sunset.com",
        "owner@villa-sunset.com",
    }


def test_cloudflare_protected_addresses_are_decoded() -> None:
    html = (FIXTURES / "cfemail.html").read_text(encoding="utf-8")
    assert extract_emails(html) == {"stay@villatirta.test", "wayan@villatirta.test"}


def test_cloudflare_decoder_rejects_garbage() -> None:
    assert decode_cloudflare_email("5a3b1a38743935") == "a@b.co"
    assert decode_cloudflare_email("zz12") is None
    assert decode_cloudflare_email("5a") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Mail: stay [at] villa-sunset [dot] com", "stay@villa-sunset.com"),
        ("Mail: stay(at)villa-sunset.com", "stay@villa-sunset.com"),
        ("Mail: stay (AT) villa-sunset (DOT) co (DOT) id", "stay@villa-sunset.co.id"),
        ("Mail: first.last {at} villa-sunset dot com", "first.last@villa-sunset.com"),
        ("Write to rsvn at villa-sunset dot com today", "rsvn@villa-sunset.com"),
        ("Write to rsvn at mail dot villa-sunset dot co dot id", "rsvn@mail.villa-sunset.co.id"),
    ],
)
def test_obfuscated_forms(text: str, expected: str) -> None:
    assert extract_emails(f"<p>{text}</p>") == {expected}


@pytest.mark.parametrize(
    "text",
    [
        "Find us at villa-sunset dot com",  # a place, not a mailbox
        "Enjoy your stay at villa-sunset dot com",
        "Email me at villa-sunset dot com",
        "Sunset drinks at eight dot Dinner follows",  # "dinner" is no top-level domain
        "Check in at villa-sunset.com from 2 pm",  # no spelled-out dot: ordinary prose
        "We arrive (at noon) and leave",
        "Option (a) villa-sunset.com or (b) phone",
    ],
)
def test_look_alikes_are_not_addresses(text: str) -> None:
    assert extract_emails(f"<p>{text}</p>") == set()


def test_obfuscation_is_not_read_from_scripts() -> None:
    html = "<script>var s = 'stay [at] villa-sunset [dot] com';</script>"
    assert extract_emails(html) == set()


def test_implausible_addresses_are_filtered() -> None:
    html = """
    <img src="/img/hero@2x.jpg"><img src="logo@3x.webp">
    <script src="https://cdn.test/npm/swiper@11.0.5/swiper.min.js"></script>
    <script>Sentry.init({dsn: "https://4f2a9c1b7d3e4a5f8b6c0d1e2f3a4b5c@o1.ingest.sentry.io/7"})
    </script>
    <input placeholder="yourname@villa-sunset.com"><input placeholder="you@example.com">
    <p>errors@sentry-next.wixpress.com name@domain.com</p>
    <a href="/go?to=%20info@villa-sunset.com">x</a>
    <p>info@villaemail.com</p>
    """
    assert extract_emails(html) == {"info@villaemail.com"}


def test_address_does_not_swallow_following_markup() -> None:
    html = "<li>info@villa-sunset.com</li><li>Phone</li><p>sales@villa-sunset.com.</p>"
    assert extract_emails(html) == {"info@villa-sunset.com", "sales@villa-sunset.com"}


@pytest.mark.parametrize(
    ("email", "kind"),
    [
        ("info@villa-sunset.com", "generic"),
        ("reservations@villa-sunset.com", "generic"),
        ("Booking.Bali@villa-sunset.com", "generic"),
        ("frontdesk@villa-sunset.com", "generic"),
        ("front-desk@villa-sunset.com", "generic"),
        ("villa2020@gmail.com", "generic"),
        ("sunsethotel@gmail.com", "generic"),
        ("privacy@villa-sunset.com", "generic"),
        ("salesmanager@villa-sunset.com", "generic"),
        ("maison.dar.saada@gmail.com", "generic"),
        ("claire.dupont@villa-sunset.com", "named"),
        ("jean.m.dupont@villa-sunset.com", "named"),
        ("lesorangers.marrakech@gmail.com", "unknown"),
        ("sunset.beach.club@gmail.com", "unknown"),
        ("c.dupont@villa-sunset.com", "named"),
        ("wayan88@gmail.com", "named"),
        ("maria+bookings@gmail.com", "named"),
        ("john@villa-sunset.com", "named"),
        ("sunsetubud@gmail.com", "unknown"),
        ("xk7q2@villa-sunset.com", "unknown"),
        ("villanueva@gmail.com", "unknown"),
    ],
)
def test_classify(email: str, kind: str) -> None:
    assert classify_email(email) == kind


def test_score_orders_roles_then_people() -> None:
    ranked = [
        "reservations@villa-sunset.com",
        "info@villa-sunset.com",
        "sales@villa-sunset.com",
        "sunsetubud@villa-sunset.com",
        "claire.dupont@villa-sunset.com",
    ]
    scores = [score_email(email, OWN) for email in ranked]
    assert scores == sorted(scores, reverse=True)
    assert len(set(scores)) == len(scores)
    assert scores[-1] > UNSUITABLE_SCORE


def test_own_domain_beats_consumer_mail_for_the_same_mailbox() -> None:
    assert score_email("info@villa-sunset.com", OWN) > score_email("info@gmail.com", OWN)
    assert score_email("info@mail.villa-sunset.com", OWN) == score_email(
        "info@villa-sunset.com", OWN
    )
    assert score_email("info@notvilla-sunset.com", OWN) == score_email("info@gmail.com", OWN)


@pytest.mark.parametrize(
    "local",
    [
        "privacy", "dpo", "gdpr", "legal", "abuse", "webmaster", "postmaster", "careers", "jobs",
        "hr", "recruitment", "press", "media", "billing", "accounts", "invoices", "noreply",
        "no-reply", "donotreply", "do-not-reply", "support", "security", "noreply-booking",
        "press.office",
    ],
)  # fmt: skip
def test_unsuitable_mailboxes_never_exceed_the_floor(local: str) -> None:
    assert score_email(f"{local}@villa-sunset.com", OWN) <= UNSUITABLE_SCORE


def test_role_words_inside_names_are_not_unsuitable() -> None:
    assert score_email("christopher@villa-sunset.com", OWN) > UNSUITABLE_SCORE  # contains "hr"
    assert score_email("express@villa-sunset.com", OWN) > UNSUITABLE_SCORE  # contains "press"


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        ("gmail.com", True),
        ("hotmail.fr", True),
        ("yahoo.co.id", True),
        ("live.com.au", True),
        ("gmx.de", True),
        ("proton.me", True),
        ("villa-sunset.com", False),
        ("hotmail.villa-sunset.com", False),
        ("notgmail.com", False),
    ],
)
def test_consumer_mail_domains(domain: str, expected: bool) -> None:
    assert is_consumer_mail_domain(domain) is expected
