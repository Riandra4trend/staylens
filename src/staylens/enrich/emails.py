"""Email addresses in a web page: extraction, classification and ranking.

Ported from the operator's Rust contact finder (``website_contacts.rs``) and adapted to
hospitality businesses:

* Extraction reads ``mailto:`` links, Cloudflare ``data-cfemail`` attributes and the raw markup
  (entities and JavaScript ``\\uXXXX`` escapes decoded first, so JSON-LD and inline data count).
  The raw markup is scanned instead of the rendered text because joining text nodes glues an
  address to the next word ("info@villa.comPhone").
* De-obfuscation runs on the visible text only and is deliberately narrow. A bracketed "at"
  (``[at]``, ``(at)``, ``{at}``) is a marker nobody writes by accident, so it is always accepted.
  The bare-word form "name at domain dot com" is ordinary English ("find us at villa dot com"),
  so it needs a spelled-out "dot", a well-known top-level domain and a local part that is not a
  pronoun or verb; anything short of that is left alone.
* Placeholder and vendor filters compare whole domains and whole local parts. The reference
  matched substrings, which also discarded real mailboxes such as ``info@villaemail.com``.
* Classification errs towards caution: a role or property word makes a mailbox "generic", a
  recognisable person makes it "named", everything else stays "unknown". No founder matching
  and no guessed addresses: only what the site publishes is ever returned.
* ``noreply`` and similar mailboxes are still extracted; ``score_email`` puts them at
  ``UNSUITABLE_SCORE`` and the finder drops them, so the rule lives in one place.
"""

from __future__ import annotations

import html as html_lib
import re
from urllib.parse import unquote

from bs4 import BeautifulSoup

from staylens.schemas.leads import EmailKind


def words(text: str) -> frozenset[str]:
    """Word lists below are kept as prose-like strings: compact, and diffs stay readable."""
    return frozenset(text.split())


UNSUITABLE_SCORE = 5

_SCORE_BOOKING = 100
_SCORE_PRIMARY = 80
_SCORE_OTHER_GENERIC = 60
_SCORE_UNKNOWN = 45
_SCORE_NAMED = 30
_OWN_DOMAIN_BONUS = 10

_LOCAL = r"[A-Za-z0-9][A-Za-z0-9._+-]*"
_DOMAIN = r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}"
# The look-behind keeps URL-encoded leftovers ("%20info@...") and tails of longer tokens out;
# the look-ahead refuses a top-level domain that runs on into more letters or digits.
_EMAIL = re.compile(rf"(?<![A-Za-z0-9._%+-]){_LOCAL}@{_DOMAIN}(?![A-Za-z0-9])")
_JS_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")
_CF_HREF = re.compile(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]+)")

_BRACKET_AT = re.compile(r"\s*[\[({]\s*(?:at|ät|@)\s*[\])}]\s*", re.IGNORECASE)
_BRACKET_DOT = re.compile(r"\s*[\[({]\s*(?:dot|punkt|punto|point|\.)\s*[\])}]\s*", re.IGNORECASE)
_WORD_DOT = re.compile(r"\s+dot\s+", re.IGNORECASE)
# After a bracketed "at" was resolved, a spelled-out "dot" behind the "@" is unambiguous.
_AT_THEN_WORD_DOTS = re.compile(r"@[A-Za-z0-9-]+(?:\s+dot\s+[A-Za-z0-9-]+)+", re.IGNORECASE)
_BARE_WORDS = re.compile(
    rf"(?<![\w.@+-])({_LOCAL})\s+at\s+((?:[A-Za-z0-9-]+\s+dot\s+)+)([A-Za-z]{{2,24}})(?![\w-])",
    re.IGNORECASE,
)
# Words that precede "at <place>" in ordinary prose and are therefore not a local part.
_BARE_LOCAL_STOPWORDS = words(
    "us me you him her them it we they here there now today online directly available located "
    "look arrive arrives arriving stay staying is are was were be been reach contact email mail "
    "write visit book booking found find or and out online information more"
)
_COMMON_TLDS = words(
    "com net org info biz co io id uk de fr es it pt nl be ch at se no dk fi ie gr tr ae sa qa "
    "om ma eg za au nz in th vn my sg ph lk mv mx br ar cl hr me travel villas holiday"
)

_ASSET_TLDS = words(
    "png jpg jpeg gif svg webp avif bmp ico css js mjs json map woff woff2 ttf otf eot mp4 webm "
    "mov mp3 pdf php html htm xml scss"
)
_NOISE_DOMAINS = frozenset(
    {
        # placeholders in form hints and template copy
        "example.com",
        "example.org",
        "example.net",
        "domain.com",
        "email.com",
        "yourdomain.com",
        "yoursite.com",
        "yourwebsite.com",
        "mysite.com",
        "mydomain.com",
        "website.com",
        "company.com",
        "test.com",
        "sample.com",
        "address.com",
        "mail.example",
        # error-tracking and site-builder plumbing
        "sentry.io",
        "sentry.dev",
        "wixpress.com",
        "sentry-next.wixpress.com",
        "sentry.wixpress.com",
    }
)
_PLACEHOLDER_LOCALS = words(
    "yourname youremail your-email your.email your_email yourmail username firstname.lastname "
    "john.doe jane.doe johndoe janedoe name example"
)
_HEX_TOKEN = re.compile(r"[0-9a-f]{20,}")

# ------------------------------------------------------------ roles

_BOOKING_ROLES = words(
    "reservations reservation reserve reserva reservas reservasi reservierung reservierungen "
    "prenotazioni buchung resa rsvn rsv booking bookings book stay stays"
)
_PRIMARY_ROLES = words(
    "info infos information informacion hello hi hola bonjour ciao halo contact contacts "
    "contactus contacto contato kontakt enquiries enquiry inquiries inquiry enquire welcome"
)
_OTHER_ROLES = words(
    "sales office reception frontdesk frontoffice concierge villa villas rentals rental mail "
    "email admin guest guests guestrelations guestservices guestservice team manager management "
    "gm owner host hotel resort hospitality events marketing service services desk general ask "
    "post studio house home apartments apartment lodge retreat riad bnb holiday holidays "
    "vacation vacations experience weddings wedding spa restaurant dining relations maison dar "
    "riad casa chez kasbah finca masseria chalet cottage bungalow suite suites rooms inn hostel "
    "guesthouse homestay"
)
_UNSUITABLE_ROLES = words(
    "privacy dpo gdpr dataprotection datenschutz legal abuse webmaster postmaster hostmaster "
    "careers career jobs job hr recruitment recruiting recruit hiring karriere press presse "
    "prensa media billing accounts accounting invoices invoice finance payments noreply "
    "donotreply support help helpdesk security compliance unsubscribe bounce bounces "
    "mailerdaemon"
)
_UNSUITABLE_PREFIXES = ("noreply", "donotreply")
# Recognised inside a longer token ("sunsethotel", "reservationsbali"). "villa" is absent on
# purpose: it is part of surnames (Villanueva, Sevilla), so it only counts as a whole token.
_BOOKING_FRAGMENTS = ("reserv", "booking")
_BUSINESS_FRAGMENTS = (
    "hotel",
    "resort",
    "rental",
    "lodge",
    "suites",
    "apartment",
    "guesthouse",
    "hostel",
    "retreat",
    "residence",
    "homestay",
)
_FIRST_NAMES = words(
    "adam ahmad ahmed alex alexander ali alice amanda amir ana andre andrea andreas andrew angela "
    "anna anne antonio ayu ben bob brian budi carlos carmen caroline catherine charles chris "
    "christian christine claire claudia dan daniel daniela david dewi diana diego dimitri dwi "
    "eko elena emily emma eric eva fatima fernando francesca francesco frank gede george "
    "giorgos giovanni giulia hannah hans hassan helen ian ibrahim indra irene ivan jack james "
    "jan jane jean jennifer jessica joao joe johan john jonathan jose joseph juan julia julie "
    "kadek karen karim kate katharina kevin ketut khalid komang laura lea linda lisa luca lucas "
    "luis made marc marco maria marie mark martin mary matt matthew max maya michael michel "
    "michelle miguel mike mohamed mohammed monica nadia natalie nick nicolas nicole nina nyoman "
    "oliver omar pablo paolo patricia patrick paul paula pedro peter philip pierre putu rachel "
    "rafael rina robert roberto rosa ryan sam samuel sandra sara sarah sari sebastian sergio "
    "simon sofia sophie stefan stephanie stephen steve steven susan thomas tim tom tony "
    "valentina victor victoria vincent wayan william yoga youssef yusuf"
)

# Tokens that show a dotted local part is a business name ("lesorangers.marrakech"), not
# first.last: articles and the destinations of the markets this studio sells to.
_NOT_PERSON_TOKENS = words(
    "the le la les el los las il lo de di du des del and et by at in bali ubud seminyak canggu "
    "uluwatu jimbaran sanur lombok gili jogja jakarta marrakech marrakesh fes fez essaouira "
    "agadir morocco maroc santorini mykonos crete corfu paros greece ibiza mallorca menorca "
    "marbella tenerife tuscany toscana amalfi capri sicily sicilia sardinia puglia como "
    "provence paris nice cannes dubai oman phuket samui krabi thailand lisbon lisboa algarve "
    "madeira tulum zanzibar mauritius maldives seychelles goa langkawi cape official"
)

_CONSUMER_DOMAINS = words(
    "gmail.com googlemail.com icloud.com me.com mac.com proton.me protonmail.com protonmail.ch "
    "pm.me web.de aol.com ymail.com rocketmail.com msn.com mail.com mail.ru yandex.ru yandex.com "
    "qq.com 163.com 126.com naver.com libero.it virgilio.it tiscali.it alice.it orange.fr "
    "wanadoo.fr free.fr laposte.net sfr.fr t-online.de freenet.de btinternet.com sky.com "
    "comcast.net verizon.net att.net bigpond.com telefonica.net terra.es tutanota.com tuta.io "
    "fastmail.com hey.com duck.com seznam.cz wp.pl o2.pl interia.pl abv.bg ukr.net bluewin.ch "
    "telenet.be skynet.be ziggo.nl kpnmail.nl sapo.pt uol.com.br bol.com.br terra.com.br "
    "zoho.com"
)
_CONSUMER_BRANDS = frozenset({"hotmail", "live", "yahoo", "gmx", "outlook"})

# Second-level labels that sit under a country code ("co.uk", "com.au", "web.id").
SECOND_LEVEL_LABELS = words("co com org net ac go gov edu or ne web my biz sch gen ltd plc nom")


# ------------------------------------------------------------ host helpers


def host_in(host: str, domains: frozenset[str] | set[str]) -> bool:
    """True when ``host`` is one of ``domains`` or a subdomain of one."""
    host = host.lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def host_has_brand(host: str, brands: frozenset[str]) -> bool:
    """True when ``host`` is ``<brand>.<public suffix>`` (or a subdomain of it) for one of
    ``brands``: ``airbnb.fr``, ``www.airbnb.co.uk``, ``hotmail.com.au``. The label directly in
    front of the suffix must be the brand, so ``airbnb.villa-sunset.com`` and ``notairbnb.com``
    do not match."""
    labels = host.lower().rstrip(".").split(".")
    for index, label in enumerate(labels):
        if label not in brands:
            continue
        suffix = labels[index + 1 :]
        if len(suffix) == 1 and 2 <= len(suffix[0]) <= 3 and suffix[0].isalpha():
            return True
        if (
            len(suffix) == 2
            and suffix[0] in SECOND_LEVEL_LABELS
            and len(suffix[1]) == 2
            and suffix[1].isalpha()
        ):
            return True
    return False


def is_consumer_mail_domain(domain: str) -> bool:
    """Free mail providers small owners use for their business (gmail.com, hotmail.fr ...)."""
    domain = domain.lower()
    return domain in _CONSUMER_DOMAINS or host_has_brand(domain, _CONSUMER_BRANDS)


# ------------------------------------------------------------ extraction


def decode_cloudflare_email(encoded: str) -> str | None:
    """Decode Cloudflare's email protection: hex bytes, the first one is the XOR key."""
    try:
        data = bytes.fromhex(encoded.strip())
    except ValueError:
        return None
    if len(data) < 2:
        return None
    try:
        return bytes(byte ^ data[0] for byte in data[1:]).decode("utf-8")
    except UnicodeDecodeError:
        return None


def is_plausible_email(email: str) -> bool:
    """False for file names, placeholders and vendor plumbing that merely look like addresses."""
    local, _, domain = email.lower().rpartition("@")
    if not local or not domain or len(email) > 254 or len(local) > 64:
        return False
    if ".." in email or local.endswith(".") or domain.startswith("-") or ".-" in domain:
        return False
    if domain.rsplit(".", 1)[-1] in _ASSET_TLDS:
        return False
    if host_in(domain, _NOISE_DOMAINS):
        return False
    return local not in _PLACEHOLDER_LOCALS and not _HEX_TOKEN.fullmatch(local)


def _deobfuscate(text: str) -> list[str]:
    """Addresses written to dodge harvesters, rebuilt from visible text."""
    found: list[str] = []
    if _BRACKET_AT.search(text):
        rebuilt = _BRACKET_DOT.sub(".", _BRACKET_AT.sub("@", text))
        rebuilt = _AT_THEN_WORD_DOTS.sub(lambda m: _WORD_DOT.sub(".", m.group(0)), rebuilt)
        found.extend(match.group(0) for match in _EMAIL.finditer(rebuilt))
    for match in _BARE_WORDS.finditer(text):
        local, middle, tld = match.group(1), match.group(2), match.group(3)
        if local.lower() in _BARE_LOCAL_STOPWORDS or tld.lower() not in _COMMON_TLDS:
            continue
        found.append(f"{local}@{_WORD_DOT.sub('.', middle).strip()}{tld}")
    return found


def extract_emails(html: str) -> set[str]:
    """Every plausible address published in ``html``, lower-cased."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[str] = []

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if href[:7].lower() == "mailto:":
            candidates.append(unquote(href[7:].split("?", 1)[0]))
        else:
            protected = _CF_HREF.search(href)
            if protected is not None:
                candidates.append(decode_cloudflare_email(protected.group(1)) or "")
    for element in soup.select("[data-cfemail]"):
        candidates.append(decode_cloudflare_email(str(element["data-cfemail"])) or "")

    raw = html_lib.unescape(_JS_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), html))
    candidates.append(raw)

    for element in soup(["script", "style", "noscript", "template"]):
        element.decompose()
    candidates.extend(_deobfuscate(soup.get_text(" ")))

    emails: set[str] = set()
    for candidate in candidates:
        for match in _EMAIL.finditer(candidate):
            email = match.group(0).lower()
            if is_plausible_email(email):
                emails.add(email)
    return emails


# ------------------------------------------------------------ classification


def _local_tokens(email: str) -> tuple[str, list[str]]:
    """(compact local part, its tokens): ``+tag`` dropped, split on ``. _ -``, digits that end
    a token removed."""
    local = email.strip().lower().rsplit("@", 1)[0].split("+", 1)[0]
    tokens = [token.rstrip("0123456789") for token in re.split(r"[._-]+", local)]
    tokens = [token for token in tokens if token]
    return "".join(tokens), tokens


def _is_unsuitable(compact: str, tokens: list[str]) -> bool:
    return (
        compact in _UNSUITABLE_ROLES
        or compact.startswith(_UNSUITABLE_PREFIXES)
        or any(token in _UNSUITABLE_ROLES for token in tokens)
    )


def _is_role_compound(token: str) -> bool:
    """Two role words written as one: salesmanager, guestrelations, generalmanager."""
    roles = _OTHER_ROLES | _PRIMARY_ROLES
    return any(token[:cut] in roles and token[cut:] in roles for cut in range(2, len(token) - 1))


def _role_score(compact: str, tokens: list[str]) -> int | None:
    """Score tier of a role mailbox, None when the local part names no role."""
    parts = {compact, *tokens}
    if parts & _BOOKING_ROLES or any(fragment in compact for fragment in _BOOKING_FRAGMENTS):
        return _SCORE_BOOKING
    if parts & _PRIMARY_ROLES:
        return _SCORE_PRIMARY
    if (
        parts & _OTHER_ROLES
        or any(fragment in compact for fragment in _BUSINESS_FRAGMENTS)
        or any(token.endswith("villas") for token in tokens)
        or any(_is_role_compound(token) for token in tokens)
    ):
        return _SCORE_OTHER_GENERIC
    return None


def _looks_like_person(tokens: list[str]) -> bool:
    if not tokens or not all(token.isalpha() and len(token) <= 20 for token in tokens):
        return False
    if any(token in _NOT_PERSON_TOKENS for token in tokens):
        return False
    if len(tokens) == 1:
        return tokens[0] in _FIRST_NAMES
    if len(tokens) == 2:  # first.last, f.last
        return len(tokens[1]) >= 2
    # first.m.last; three full words are more often a business name (maison.dar.saada)
    return len(tokens) == 3 and (len(tokens[1]) == 1 or tokens[0] in _FIRST_NAMES)


def classify_email(email: str) -> EmailKind:
    """ "generic" for role and property mailboxes, "named" for a person, else "unknown"."""
    compact, tokens = _local_tokens(email)
    if _is_unsuitable(compact, tokens) or _role_score(compact, tokens) is not None:
        return "generic"
    if _looks_like_person(tokens):
        return "named"
    return "unknown"


def score_email(email: str, site_domains: set[str]) -> int:
    """Rank of ``email`` as the recipient of a sales enquiry; higher is better.

    Booking mailboxes > info / hello / contact > other role mailboxes > unclassified > named
    people; an address on one of ``site_domains`` beats the same mailbox on any other domain.
    Mailboxes that must not receive a sales message score ``UNSUITABLE_SCORE``.
    """
    compact, tokens = _local_tokens(email)
    if _is_unsuitable(compact, tokens):
        return UNSUITABLE_SCORE
    score = _role_score(compact, tokens)
    if score is None:
        score = _SCORE_NAMED if _looks_like_person(tokens) else _SCORE_UNKNOWN
    domain = email.strip().lower().rsplit("@", 1)[-1]
    if host_in(domain, {d.lower() for d in site_domains}):
        score += _OWN_DOMAIN_BONUS
    return score
