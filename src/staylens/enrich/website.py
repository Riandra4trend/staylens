"""Find the business email address on a property's own website.

Ported from the operator's Rust contact finder and changed where hospitality sites differ:

* The crawl follows the homepage's own links instead of probing fixed paths: a riad's contact
  page is ``/contactez-nous``, a German apartment publishes its address under ``/impressum``.
  Links are matched on their path and their text in the major European languages, Arabic and
  Indonesian and ranked contact > legal notice > about. At most two pages per kind are taken
  before the remaining budget is filled, so five translations of the contact page cannot crowd
  out the legal notice. Only when the homepage links none of these (a JavaScript shell) are the
  reference's fixed paths probed, and probing stops after two misses in a row so guessed URLs
  never trip the host's circuit breaker.
* Accepted addresses are on the site's own registrable domain (the typed one and the one the
  homepage redirected to) or on a consumer mail provider, because small owners publish a Gmail
  address. Every other domain is a web agency, booking engine or template credit and is
  rejected. Without the public-suffix list (no new dependency) the registrable domain is
  derived from the usual ``co.uk`` / ``com.au`` second levels plus the shared hosting suffixes
  below; an exotic suffix makes the domain one label too long, which only rejects more.
* Nothing is guessed: an address is returned only if a fetched page publishes it.
* A homepage that redirects to an OTA or a social network yields no contacts instead of
  treating that platform as the property's own domain.
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from staylens.config import EnrichConfig
from staylens.enrich.emails import (
    SECOND_LEVEL_LABELS,
    UNSUITABLE_SCORE,
    classify_email,
    extract_emails,
    host_has_brand,
    host_in,
    is_consumer_mail_domain,
    score_email,
    words,
)
from staylens.enrich.mx import has_mx
from staylens.errors import ConfigError, FetchError
from staylens.fetch.http import HttpFetcher
from staylens.schemas.leads import Contact

# The reference's candidate paths (minus the homepage), contact first.
FALLBACK_PATHS: tuple[str, ...] = ("/contact", "/about", "/about-us", "/team", "/company")
_MAX_FALLBACK_MISSES = 2
_MAX_PER_KIND_FIRST_PASS = 2
_MAX_LINK_TEXT = 60

# OTAs, marketplaces, social networks, link-in-bio pages, map links and URL shorteners:
# matched with their subdomains.
_NOT_OWN_DOMAINS = words(
    "booking.com agoda.com vrbo.com homeaway.com hotels.com trip.com ctrip.com traveloka.com "
    "tiket.com pegipegi.com hostelworld.com priceline.com orbitz.com travelocity.com "
    "hotelscombined.com holidaylettings.co.uk plumguide.com luxuryretreats.com "
    "holidaycheck.de hrs.com hrs.de despegar.com makemytrip.com goibibo.com almosafer.com "
    "wego.com skyscanner.net "
    "facebook.com fb.com fb.me m.me instagram.com instagr.am tiktok.com x.com twitter.com t.co "
    "youtube.com youtu.be linkedin.com threads.net threads.com t.me telegram.me snapchat.com "
    "line.me whatsapp.com wa.me wa.link "
    "linktr.ee linkin.bio beacons.ai bio.link lnk.bio taplink.cc campsite.bio msha.ke "
    "heylink.me linkr.bio s.id "
    "goo.gl g.page g.co bit.ly tinyurl.com t.ly cutt.ly rebrand.ly ow.ly is.gd buff.ly "
    "waze.com bing.com business.site"
)
# The same companies under any country suffix (airbnb.fr, google.co.id, expedia.com.au).
_NOT_OWN_BRANDS = words("airbnb expedia tripadvisor google kayak trivago pinterest yelp")
# Site builders: the builder's own host is a placeholder, a customer's subdomain is a website.
_BUILDER_HOSTS = words(
    "wix.com wixsite.com squarespace.com godaddy.com godaddysites.com wordpress.com "
    "wordpress.org weebly.com webflow.io webflow.com blogspot.com jimdo.com jimdosite.com "
    "site123.com carrd.co"
)
# Hosting suffixes under which every customer gets a label: the registrable domain is one
# label longer than the suffix.
_SHARED_SUFFIXES = words(
    "wixsite.com wordpress.com blogspot.com weebly.com webflow.io squarespace.com "
    "godaddysites.com jimdosite.com jimdofree.com site123.me carrd.co github.io pages.dev "
    "netlify.app vercel.app web.app firebaseapp.com myshopify.com mystrikingly.com "
    "webnode.page webnode.com ueniweb.com lodgify.com"
)

_ASSET_EXTENSIONS = tuple(
    words(
        ".pdf .jpg .jpeg .png .gif .webp .avif .svg .zip .doc .docx .xls .xlsx .mp4 .mov .mp3 "
        ".ics .vcf .xml .json .css .js"
    )
)

LinkKind = int  # 0 contact, 1 legal notice, 2 about: lower is fetched first
_KIND_KEYWORDS: tuple[tuple[str, ...], ...] = (
    (
        "contact",
        "kontak",
        "contatt",
        "contato",
        "get in touch",
        "reach us",
        "find us",
        "nous joindre",
        "nous ecrire",
        "escribenos",
        "scrivici",
        "schreiben sie uns",
        "enquir",
        "inquir",
        "anfrage",
        "hubungi",
        "kapcsolat",
        "iletisim",
        "επικοινων",
        "контакт",
        "اتصل",
        "تواصل",
    ),
    (
        "impressum",
        "imprint",
        "legal",
        "mentions legales",
        "aviso legal",
        "note legali",
        "notas legais",
        "informacion legal",
        "rechtliches",
        "colofon",
        "الشروط القانونية",
        "إشعار قانوني",
    ),
    (
        "about",
        "uber uns",
        "ueber uns",
        "uberuns",
        "ueberuns",
        "chi siamo",
        "chisiamo",
        "qui sommes nous",
        "a propos",
        "apropos",
        "sobre nosotros",
        "quienes somos",
        "nosotros",
        "sobre nos",
        "quem somos",
        "over ons",
        "om oss",
        "o nas",
        "tentang",
        "our story",
        "notre histoire",
        "team",
        "من نحن",
        "نبذة",
    ),
)


_INSTAGRAM_RESERVED = words(
    "p reel reels explore accounts stories tv share direct about developer legal"
)
_FACEBOOK_RESERVED = words(
    "sharer sharer.php share share.php dialog plugins tr login login.php l.php hashtag events "
    "groups watch help policies privacy legal home.php photo.php photo story.php permalink.php "
    "business ads"
)


@dataclass(frozen=True)
class WebsiteContacts:
    contacts: list[Contact]
    pages_fetched: list[str]
    whatsapp: str | None
    phones: list[str]
    social: dict[str, str]
    final_host: str | None


# ------------------------------------------------------------ hosts


def _with_scheme(url: str) -> str:
    url = url.strip()
    # "villa.com:8080" has no scheme; "mailto:x" and "http://x" do.
    return url if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:(?!\d)", url) else f"https://{url}"


def _bare_host(url: str) -> str:
    """Lower-case host of ``url`` without ``www.``; '' when there is none."""
    try:
        host = urlsplit(_with_scheme(url)).hostname or ""
    except ValueError:
        return ""
    return host.lower().rstrip(".").removeprefix("www.")


def registrable_domain(host: str) -> str:
    """The part of ``host`` its owner registered: ``book.villa.co.id`` -> ``villa.co.id``,
    ``sunset.wixsite.com`` -> ``sunset.wixsite.com``."""
    host = host.lower().rstrip(".").removeprefix("www.")
    labels = host.split(".")
    for suffix in _SHARED_SUFFIXES:
        if host.endswith("." + suffix):
            return ".".join(labels[-(suffix.count(".") + 2) :])
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL_LABELS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def is_own_website(url: str) -> bool:
    """True when ``url`` is a site the property runs itself, False for OTAs, marketplaces,
    social networks, link-in-bio pages, map links, shorteners and site-builder placeholders."""
    try:
        scheme = urlsplit(_with_scheme(url)).scheme.lower()
    except ValueError:
        return False
    host = _bare_host(url)
    if scheme not in ("http", "https") or "." not in host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    if host_in(host, _NOT_OWN_DOMAINS) or host_has_brand(host, _NOT_OWN_BRANDS):
        return False
    return host not in _BUILDER_HOSTS


# ------------------------------------------------------------ link discovery


def _fold(text: str) -> str:
    """Lower-case, accents stripped, every run of punctuation turned into one space."""
    decomposed = unicodedata.normalize("NFKD", text.lower().replace("ß", "ss"))
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[\W_]+", " ", plain).strip()


def _keyword_pattern(keywords: tuple[str, ...]) -> re.Pattern[str]:
    # Latin keywords must start a word ("about" must not match "roundabout"); they may run on
    # ("contact" covers contacto / contactez). Other scripts attach prefixes, so plain substring.
    parts = [
        (rf"(?:^|(?<=\s)){re.escape(word)}" if word.isascii() else re.escape(word))
        for word in map(_fold, keywords)
    ]
    return re.compile("|".join(parts))


_KIND_PATTERNS = tuple(_keyword_pattern(keywords) for keywords in _KIND_KEYWORDS)


def _link_kind(text: str) -> LinkKind | None:
    folded = _fold(text)
    for kind, pattern in enumerate(_KIND_PATTERNS):
        if pattern.search(folded):
            return kind
    return None


def _page_key(url: str) -> str:
    """Identity of a page for de-duplication: scheme, ``www.`` and fragment do not matter."""
    parts = urlsplit(urldefrag(url).url)
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    return f"{host}{path}?{parts.query}" if parts.query else f"{host}{path}"


def contact_page_links(html: str, base_url: str, site_domains: set[str]) -> list[str]:
    """Same-site links of a homepage that lead to a contact, legal-notice or about page, in
    fetch order (see the module docstring for the ranking)."""
    soup = BeautifulSoup(html, "html.parser")
    seen = {_page_key(base_url)}
    ranked: list[tuple[LinkKind, int, str]] = []
    for order, anchor in enumerate(soup.find_all("a", href=True)):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#"):
            continue
        try:
            url = urldefrag(urljoin(base_url, href)).url
            parts = urlsplit(url)
        except ValueError:
            continue
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or registrable_domain(host) not in site_domains:
            continue
        if parts.path.lower().endswith(_ASSET_EXTENSIONS):
            continue
        kind = _link_kind(unquote(f"{parts.path} {parts.query}"))
        if kind is None:
            label = " ".join(
                [
                    anchor.get_text(" ", strip=True),
                    str(anchor.get("title") or ""),
                    str(anchor.get("aria-label") or ""),
                ]
            ).strip()
            if len(label) <= _MAX_LINK_TEXT:
                kind = _link_kind(label)
        if kind is None:
            continue
        key = _page_key(url)
        if key in seen:
            continue
        seen.add(key)
        ranked.append((kind, order, url))
    ranked.sort()
    first: list[tuple[LinkKind, int, str]] = []
    rest: list[tuple[LinkKind, int, str]] = []
    taken: dict[LinkKind, int] = {}
    for item in ranked:
        if taken.get(item[0], 0) < _MAX_PER_KIND_FIRST_PASS:
            taken[item[0]] = taken.get(item[0], 0) + 1
            first.append(item)
        else:
            rest.append(item)
    return [url for _, _, url in first + rest]


# ------------------------------------------------------------ phones, WhatsApp, social


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def normalize_phone(raw: str) -> str | None:
    """``tel:`` value -> digits with an optional leading ``+``; None when it is not a phone
    number. Extensions (``;ext=``, ``,``) are dropped and ``00`` becomes ``+``."""
    value = re.split(r"[;,xp]", unquote(raw).strip().lower(), maxsplit=1)[0]
    digits = _digits(value)
    international = value.lstrip().startswith("+")
    if not international and digits.startswith("00"):
        digits, international = digits[2:], True
    if not 7 <= len(digits) <= 15:
        return None
    return f"+{digits}" if international else digits


def _whatsapp_number(href: str) -> str | None:
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    host = (parts.hostname or "").lower().removeprefix("www.")
    number = ""
    if parts.scheme.lower() == "whatsapp" or host in (
        "api.whatsapp.com",
        "web.whatsapp.com",
        "whatsapp.com",
    ):
        number = _digits(unquote((parse_qs(parts.query).get("phone") or [""])[0]))
    elif host == "wa.me":
        segment = unquote(parts.path.strip("/").split("/", 1)[0])
        if re.fullmatch(r"[+\d\s().-]+", segment):
            number = _digits(segment)
    return number if 7 <= len(number) <= 15 else None


def _social_profile(href: str) -> tuple[str, str] | None:
    """("instagram" | "facebook", canonical profile URL) for a profile link, else None."""
    try:
        parts = urlsplit(f"https:{href}" if href.startswith("//") else href)
    except ValueError:
        return None
    host = (parts.hostname or "").lower().removeprefix("www.")
    segments = [segment for segment in parts.path.split("/") if segment]
    if not segments:
        return None
    head = segments[0].lower()
    if host == "instagram.com":
        if head in _INSTAGRAM_RESERVED or not re.fullmatch(r"[a-z0-9._]+", head):
            return None
        return "instagram", f"https://www.instagram.com/{segments[0]}/"
    if host in ("facebook.com", "m.facebook.com", "web.facebook.com", "fb.com"):
        if head == "profile.php":
            profile_id = _digits((parse_qs(parts.query).get("id") or [""])[0])
            if not profile_id:
                return None
            return "facebook", f"https://www.facebook.com/profile.php?id={profile_id}"
        if head in _FACEBOOK_RESERVED or re.fullmatch(r"v\d+\.\d+", head):
            return None
        keep = {"pages": 3, "people": 3, "p": 2}.get(head, 1)
        if len(segments) < keep:
            return None
        return "facebook", "https://www.facebook.com/" + "/".join(segments[:keep])
    return None


@dataclass
class _Extras:
    whatsapp: str | None
    phones: list[str]
    social: dict[str, str]


def _collect_extras(html: str, extras: _Extras) -> None:
    soup = BeautifulSoup(html, "html.parser")
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        scheme = href.split(":", 1)[0].lower() if ":" in href else ""
        if scheme in ("tel", "callto"):
            phone = normalize_phone(href.split(":", 1)[1])
            if phone is not None and phone not in extras.phones:
                extras.phones.append(phone)
            continue
        if extras.whatsapp is None:
            extras.whatsapp = _whatsapp_number(href)
        profile = _social_profile(href)
        if profile is not None:
            extras.social.setdefault(*profile)


# ------------------------------------------------------------ finder


def find_contacts(
    website: str,
    http: HttpFetcher,
    cfg: EnrichConfig,
    *,
    mx_lookup: Callable[[str], bool | None] = has_mx,
) -> WebsiteContacts:
    """Read the homepage and up to ``cfg.max_pages - 1`` contact / legal / about pages of
    ``website`` and return the addresses a sales enquiry may go to, best first.

    Raises ConfigError when ``website`` is not the property's own site and FetchError when the
    homepage cannot be fetched; sub-pages that fail or are refused by robots.txt are skipped.
    """
    if not is_own_website(website):
        raise ConfigError(f"not a property's own website: {website!r}")
    start_url = _with_scheme(website)
    if not urlsplit(start_url).path:
        start_url = urljoin(start_url, "/")
    home = http.get(start_url)
    final_host = _bare_host(home.final_url) or None
    pages_fetched = [home.final_url]
    extras = _Extras(whatsapp=None, phones=[], social={})
    if not is_own_website(home.final_url):
        return WebsiteContacts([], pages_fetched, None, [], {}, final_host)

    site_domains = {registrable_domain(_bare_host(start_url))}
    site_domains.add(registrable_domain(_bare_host(home.final_url)))

    found: dict[str, str] = {}  # email -> page that published it first

    def read(url: str, html: str) -> None:
        for email in sorted(extract_emails(html)):
            found.setdefault(email, url)
        _collect_extras(html, extras)

    read(home.final_url, home.html)
    budget = cfg.max_pages - 1
    links = contact_page_links(home.html, home.final_url, site_domains)
    guessing = not links
    if guessing:
        links = [urljoin(home.final_url, path) for path in FALLBACK_PATHS]
    seen = {_page_key(home.final_url)}
    misses = 0
    for url in links:
        if len(pages_fetched) > budget or (guessing and misses >= _MAX_FALLBACK_MISSES):
            break
        try:
            page = http.get(url)
        except FetchError:
            misses += 1
            continue
        misses = 0
        key = _page_key(page.final_url)
        if key in seen or registrable_domain(_bare_host(page.final_url)) not in site_domains:
            continue  # redirected back to a page already read, or off the site
        seen.add(key)
        pages_fetched.append(page.final_url)
        read(page.final_url, page.html)

    mx_cache: dict[str, bool | None] = {}
    contacts: list[Contact] = []
    for email, source_url in found.items():
        domain = email.rsplit("@", 1)[1]
        if not (host_in(domain, site_domains) or is_consumer_mail_domain(domain)):
            continue
        score = score_email(email, site_domains)
        if score <= UNSUITABLE_SCORE:
            continue
        mx_ok: bool | None = None
        if cfg.verify_mx:
            if domain not in mx_cache:
                mx_cache[domain] = mx_lookup(domain)
            mx_ok = mx_cache[domain]
            if mx_ok is False:
                continue
        contacts.append(
            Contact(
                email=email,
                kind=classify_email(email),
                origin="website",
                source_url=source_url,
                score=score,
                mx_ok=mx_ok,
            )
        )
    contacts.sort(key=lambda contact: (-contact.score, contact.email))
    return WebsiteContacts(
        contacts=contacts,
        pages_fetched=pages_fetched,
        whatsapp=extras.whatsapp,
        phones=extras.phones,
        social=extras.social,
        final_host=final_host,
    )
