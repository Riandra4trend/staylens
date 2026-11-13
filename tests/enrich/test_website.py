"""The crawl: which pages are read, which addresses survive, what else is collected."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

import httpx
import pytest

from staylens.config import AppConfig, EnrichConfig
from staylens.enrich.website import (
    contact_page_links,
    find_contacts,
    is_own_website,
    normalize_phone,
    registrable_domain,
)
from staylens.errors import BlockedError, ConfigError, FetchError
from staylens.fetch.http import HttpFetcher
from staylens.fetch.throttle import HostThrottle

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "enrich"
RIAD = "https://riad-les-orangers.test"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def page(body: str) -> str:
    return f"<!doctype html><html><head><title>Villa</title></head><body>{body}</body></html>"


class Site:
    """A fake web: ``{url: html | httpx.Response}``; everything else answers 404."""

    def __init__(self, pages: Mapping[str, str | httpx.Response]) -> None:
        self.pages = dict(pages)
        self.requested: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if not url.endswith("/robots.txt"):
            self.requested.append(url)
        answer = self.pages.get(url)
        if answer is None:
            return httpx.Response(404, text="not found")
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, html=answer)

    def fetcher(self) -> HttpFetcher:
        return HttpFetcher(
            AppConfig(), transport=httpx.MockTransport(self.handler), throttle=HostThrottle(0, 0)
        )


def mx_always(verdict: bool | None) -> Callable[[str], bool | None]:
    return lambda domain: verdict


def riad_site() -> Site:
    return Site(
        {
            f"{RIAD}/": fixture("home_fr.html"),
            f"{RIAD}/page/12": fixture("contact_fr.html"),
            f"{RIAD}/mentions-legales": fixture("legal_fr.html"),
            f"{RIAD}/qui-sommes-nous": page("<p>Depuis 2009.</p>"),
        }
    )


def test_french_site_end_to_end() -> None:
    site = riad_site()
    with site.fetcher() as http:
        result = find_contacts(RIAD, http, EnrichConfig(), mx_lookup=mx_always(True))

    # contact page (found by its link text), then the legal notice, then the about page
    assert result.pages_fetched == [
        f"{RIAD}/",
        f"{RIAD}/page/12",
        f"{RIAD}/mentions-legales",
        f"{RIAD}/qui-sommes-nous",
    ]
    assert site.requested == result.pages_fetched  # rooms, gallery, PDF, OTA never requested
    assert [(c.email, c.kind) for c in result.contacts] == [
        ("reservations@riad-les-orangers.test", "generic"),
        ("info@riad-les-orangers.test", "generic"),
        ("direction@riad-les-orangers.test", "unknown"),
        ("lesorangers.marrakech@gmail.com", "unknown"),
        ("claire.dupont@riad-les-orangers.test", "named"),
    ]
    scores = [c.score for c in result.contacts]
    assert scores == sorted(scores, reverse=True)
    assert all(c.origin == "website" and c.mx_ok is True for c in result.contacts)
    by_email = {c.email: c for c in result.contacts}
    assert by_email["info@riad-les-orangers.test"].source_url == f"{RIAD}/page/12"
    assert by_email["direction@riad-les-orangers.test"].source_url == f"{RIAD}/mentions-legales"
    assert result.final_host == "riad-les-orangers.test"


def test_whatsapp_phones_and_social_profiles() -> None:
    with riad_site().fetcher() as http:
        result = find_contacts(RIAD, http, EnrichConfig(max_pages=1), mx_lookup=mx_always(True))
    assert result.pages_fetched == [f"{RIAD}/"]
    assert result.whatsapp == "212661234567"
    assert result.phones == ["+212524381234", "+212661234567"]
    assert result.social == {
        "instagram": "https://www.instagram.com/riadlesorangers/",
        "facebook": "https://www.facebook.com/RiadLesOrangers",
    }


def test_whatsapp_api_link_and_unusable_links() -> None:
    home = page(
        '<a href="https://wa.me/message/ABCDEF123">chat</a>'
        '<a href="https://api.whatsapp.com/send?phone=%2B62%20812-3456-7890&text=Hi">chat</a>'
        '<a href="tel:12">short</a><a href="tel:+62 361 123456;ext=4">call</a>'
        '<a href="https://www.facebook.com/profile.php?id=1000123&ref=x">fb</a>'
    )
    with Site({"https://villa.test/": home}).fetcher() as http:
        result = find_contacts("villa.test", http, EnrichConfig(max_pages=1, verify_mx=False))
    assert result.whatsapp == "6281234567890"
    assert result.phones == ["+62361123456"]
    assert result.social == {"facebook": "https://www.facebook.com/profile.php?id=1000123"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+44 (0)20 7946-0958", "+4402079460958"),
        ("0044 20 7946 0958", "+442079460958"),
        ("0361 123456", "0361123456"),
        ("+1-555-0100,22", "+15550100"),
        ("call-us", None),
    ],
)
def test_normalize_phone(raw: str, expected: str | None) -> None:
    assert normalize_phone(raw) == expected


def test_third_party_domains_are_rejected_and_consumer_mail_is_kept() -> None:
    home = page(
        "<p>villa.sunset@gmail.com, owner@hotmail.co.uk, hello@villa.test</p>"
        "<p>Design: hello@pixel-agency.test. Engine: info@bookingengine.test</p>"
        "<p>info@notvilla.test info@villa.test.evil.test</p>"
    )
    with Site({"https://villa.test/": home}).fetcher() as http:
        result = find_contacts(
            "https://villa.test", http, EnrichConfig(max_pages=1, verify_mx=False)
        )
    assert [c.email for c in result.contacts] == [
        "hello@villa.test",
        "owner@hotmail.co.uk",
        "villa.sunset@gmail.com",
    ]
    assert all(c.mx_ok is None for c in result.contacts)


def test_subdomain_site_accepts_the_parent_domain_mailbox() -> None:
    home = page("<p>info@villa.co.id stay@mail.villa.co.id info@other.co.id</p>")
    with Site({"https://book.villa.co.id/": home}).fetcher() as http:
        result = find_contacts(
            "https://book.villa.co.id", http, EnrichConfig(max_pages=1, verify_mx=False)
        )
    assert {c.email for c in result.contacts} == {"info@villa.co.id", "stay@mail.villa.co.id"}


def test_redirect_to_another_host_widens_the_allowed_domains() -> None:
    new_home = page(
        '<a href="/kontakt">Kontakt</a><p>info@villa-old.test agency@elsewhere.test</p>'
    )
    site = Site(
        {
            "https://villa-old.test/": httpx.Response(
                301, headers={"Location": "https://www.villa-new.test/"}
            ),
            "https://www.villa-new.test/": new_home,
            "https://www.villa-new.test/kontakt": page("<p>stay@villa-new.test</p>"),
        }
    )
    with site.fetcher() as http:
        result = find_contacts("villa-old.test", http, EnrichConfig(verify_mx=False))
    assert result.final_host == "villa-new.test"
    assert result.pages_fetched == [
        "https://www.villa-new.test/",
        "https://www.villa-new.test/kontakt",
    ]
    assert [c.email for c in result.contacts] == ["stay@villa-new.test", "info@villa-old.test"]


def test_homepage_redirecting_to_a_platform_yields_nothing() -> None:
    site = Site(
        {
            "https://villa.test/": httpx.Response(
                302, headers={"Location": "https://www.facebook.com/villatest"}
            ),
            "https://www.facebook.com/villatest": page("<p>help@facebook.com x@gmail.com</p>"),
        }
    )
    with site.fetcher() as http:
        result = find_contacts("villa.test", http, EnrichConfig(verify_mx=False))
    assert result.contacts == []
    assert result.final_host == "facebook.com"
    assert result.pages_fetched == ["https://www.facebook.com/villatest"]


def test_sub_page_refused_by_robots_or_failing_is_skipped() -> None:
    home = page(
        '<a href="/contact">Contact</a><a href="/impressum">Impressum</a>'
        '<a href="/about">About</a><p>hello@villa.test</p>'
    )
    site = Site(
        {
            "https://villa.test/robots.txt": httpx.Response(
                200, text="User-agent: *\nDisallow: /contact\n"
            ),
            "https://villa.test/": home,
            "https://villa.test/contact": page("<p>secret@villa.test</p>"),
            "https://villa.test/about": page("<p>stay@villa.test</p>"),
        }
    )
    with site.fetcher() as http:
        result = find_contacts("https://villa.test/", http, EnrichConfig(verify_mx=False))
    assert "https://villa.test/contact" not in site.requested  # robots.txt was obeyed
    assert "https://villa.test/impressum" in site.requested  # 404: tried, then skipped
    assert result.pages_fetched == ["https://villa.test/", "https://villa.test/about"]
    assert [c.email for c in result.contacts] == ["stay@villa.test", "hello@villa.test"]


def test_unreachable_homepage_raises() -> None:
    with Site({}).fetcher() as http, pytest.raises(FetchError) as info:
        find_contacts("https://villa.test", http, EnrichConfig(verify_mx=False))
    assert info.value.status == 404


def test_homepage_refused_by_robots_raises() -> None:
    site = Site(
        {
            "https://villa.test/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /"),
            "https://villa.test/": page("<p>info@villa.test</p>"),
        }
    )
    with site.fetcher() as http, pytest.raises(BlockedError):
        find_contacts("https://villa.test", http, EnrichConfig(verify_mx=False))


@pytest.mark.parametrize(
    "website", ["https://www.booking.com/hotel/id/villa.html", "instagram.com/villa", ""]
)
def test_platform_url_is_a_caller_bug(website: str) -> None:
    with Site({}).fetcher() as http, pytest.raises(ConfigError):
        find_contacts(website, http, EnrichConfig())


def test_mx_false_drops_the_address_and_unknown_keeps_it() -> None:
    home = page("<p>info@villa.test stay@dead-domain.test owner@gmail.com</p>")
    verdicts: dict[str, bool | None] = {"villa.test": None, "dead-domain.test": False}
    asked: list[str] = []

    def lookup(domain: str) -> bool | None:
        asked.append(domain)
        return verdicts.get(domain, True)

    site = Site(
        {
            "https://dead-domain.test/": httpx.Response(
                301, headers={"Location": "https://villa.test/"}
            ),
            "https://villa.test/": home,
        }
    )
    with site.fetcher() as http:
        result = find_contacts(
            "dead-domain.test", http, EnrichConfig(max_pages=1), mx_lookup=lookup
        )
    assert [(c.email, c.mx_ok) for c in result.contacts] == [
        ("info@villa.test", None),
        ("owner@gmail.com", True),
    ]
    assert sorted(asked) == ["dead-domain.test", "gmail.com", "villa.test"]  # once per domain


def test_unsuitable_mailboxes_are_dropped() -> None:
    home = page(
        "<p>privacy@villa.test noreply@villa.test jobs@villa.test support@villa.test "
        "press@villa.test webmaster@gmail.com concierge@villa.test</p>"
    )
    with Site({"https://villa.test/": home}).fetcher() as http:
        result = find_contacts("villa.test", http, EnrichConfig(max_pages=1, verify_mx=False))
    assert [c.email for c in result.contacts] == ["concierge@villa.test"]


def test_fallback_paths_when_the_homepage_links_nothing() -> None:
    site = Site(
        {
            "https://villa.test/": page('<div id="app"></div><a href="/rooms">Rooms</a>'),
            "https://villa.test/contact": page("<p>stay@villa.test</p>"),
            "https://villa.test/company": page("<p>never@villa.test</p>"),
        }
    )
    with site.fetcher() as http:
        result = find_contacts("villa.test", http, EnrichConfig(verify_mx=False))
    # /about and /about-us miss in a row, so /team and /company are not probed
    assert site.requested == [
        "https://villa.test/",
        "https://villa.test/contact",
        "https://villa.test/about",
        "https://villa.test/about-us",
    ]
    assert [c.email for c in result.contacts] == ["stay@villa.test"]


def test_page_budget_keeps_one_slot_for_each_kind() -> None:
    base = "https://seeblick.test/"
    links = contact_page_links(fixture("home_de.html"), base, {"seeblick.test"})
    # two contact pages, then the legal notice and the about page, then the other translations
    assert links == [
        "https://seeblick.test/de/kontakt",
        "https://seeblick.test/en/contact",
        "https://seeblick.test/impressum",
        "https://seeblick.test/ueber-uns",
        "https://seeblick.test/fr/contact",
        "https://seeblick.test/it/contatti",
    ]
    site = Site({base: fixture("home_de.html")} | {url: page("<p>x</p>") for url in links})
    with site.fetcher() as http:
        result = find_contacts(base, http, EnrichConfig(max_pages=4, verify_mx=False))
    assert result.pages_fetched == [base, *links[:3]]


@pytest.mark.parametrize(
    ("label", "href", "found"),
    [
        ("Kontakt", "/k", True),
        ("Contacto", "/c", True),
        ("Contatti", "/c", True),
        ("Contato", "/c", True),
        ("اتصل بنا", "/ar/c", True),
        ("Hubungi Kami", "/h", True),
        ("Kontak", "/k", True),
        ("Über uns", "/u", True),
        ("Chi siamo", "/c", True),
        ("Aviso legal", "/a", True),
        ("x", "/qui-sommes-nous", True),
        ("x", "/%C3%BCber-uns/", True),
        ("x", "/mentions-l%C3%A9gales", True),
        ("Rooms", "/rooms", False),
        ("Roundabout tours", "/tours", False),
        ("Contact", "mailto:info@villa.test", False),
        ("Contact", "https://elsewhere.test/contact", False),
        ("Contact", "/contact-form.pdf", False),
        ("Contact", "/#contact", False),
    ],
)
def test_link_discovery_by_language(label: str, href: str, found: bool) -> None:
    html = page(f'<a href="{href}">{label}</a>')
    assert bool(contact_page_links(html, "https://villa.test/", {"villa.test"})) is found


@pytest.mark.parametrize(
    ("url", "own"),
    [
        ("https://www.villa-sunset.com/", True),
        ("villa-sunset.co.id", True),
        ("https://notbooking.com", True),
        ("https://booking.villa-sunset.com", True),
        ("https://airbnb.villa-sunset.com", True),
        ("https://mybooking.com.villa.test", True),
        ("https://sunset.wixsite.com/villa", True),
        ("https://sunsetvilla.wordpress.com", True),
        ("https://www.booking.com/hotel/id/x.html", False),
        ("https://secure.booking.com/x", False),
        ("https://www.agoda.com/x", False),
        ("https://www.airbnb.co.uk/rooms/1", False),
        ("https://fr.airbnb.com/rooms/1", False),
        ("https://www.expedia.com.au/x", False),
        ("https://www.tripadvisor.co.id/Hotel", False),
        ("https://www.vrbo.com/1", False),
        ("https://hotels.com/ho1", False),
        ("https://id.trip.com/hotels", False),
        ("https://www.traveloka.com/x", False),
        ("https://www.tiket.com/x", False),
        ("https://m.facebook.com/villa", False),
        ("https://www.instagram.com/villa/", False),
        ("https://www.tiktok.com/@villa", False),
        ("https://x.com/villa", False),
        ("https://twitter.com/villa", False),
        ("https://youtube.com/@villa", False),
        ("https://linktr.ee/villa", False),
        ("https://wa.me/628123456789", False),
        ("https://maps.google.com/?cid=1", False),
        ("https://www.google.co.id/maps/place/x", False),
        ("https://maps.app.goo.gl/abc", False),
        ("https://bit.ly/3abc", False),
        ("https://www.wix.com/", False),
        ("mailto:info@villa-sunset.com", False),
        ("localhost", False),
        ("http://192.168.1.10/", False),
        ("", False),
    ],
)
def test_is_own_website(url: str, own: bool) -> None:
    assert is_own_website(url) is own


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("www.villa-sunset.com", "villa-sunset.com"),
        ("book.villa.co.id", "villa.co.id"),
        ("villa.com.au", "villa.com.au"),
        ("sunset.wixsite.com", "sunset.wixsite.com"),
        ("a.b.villa.fr", "villa.fr"),
    ],
)
def test_registrable_domain(host: str, expected: str) -> None:
    assert registrable_domain(host) == expected
