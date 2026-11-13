"""Market catalogue: the cold B2B email posture of each country we may write to.

Ported from the operator's existing outreach tool so both tools judge a country the same way,
plus the Gulf markets this project targets (SA, QA, KW, BH, OM). Notes are working guidance for
a seller, not legal advice; ``outreach.market_overrides`` lets the operator replace a level
with their own assessment (see ``compliance.decide``).

A country that is not listed resolves to ``None``, never to a guess: ``compliance.decide``
then applies the cautious international rule. The property's own country wins over anything a
host name suggests, because a villa in Dubai managed from a ``.de`` address is still reached
in Dubai; the TLD is only consulted when the country is missing or unlisted.
"""

from __future__ import annotations

from staylens.schemas.outreach import ComplianceLevel, Market

_CONSENT_FIRST = (
    "First touch via the contact form, a phone call about a concrete need, LinkedIn or a "
    "referral; email once they opt in."
)
_LEGAL_PERSONS = (
    "Cold email to legal persons and generic company addresses is acceptable with a clear "
    "opt-out; named individuals and sole traders need consent."
)
_CONSENT_USUAL = (
    f"Prior consent is usually required for commercial email, even B2B. {_CONSENT_FIRST}"
)
_RELEVANT_COMPANY = (
    "Keep cold email to relevant company addresses, identify yourself and honour opt-outs promptly."
)


def _market(
    code: str,
    name: str,
    region: str,
    time_zone: str,
    compliance: ComplianceLevel,
    note: str,
    tlds: tuple[str, ...] | None = None,
) -> Market:
    return Market(
        code=code,
        name=name,
        region=region,
        time_zone=time_zone,
        compliance=compliance,
        compliance_note=note,
        tlds=list(tlds) if tlds is not None else [code.lower()],
    )


MARKETS: tuple[Market, ...] = (
    _market(
        "GB",
        "United Kingdom",
        "uk_ie",
        "Europe/London",
        "caution",
        "PECR lets you email corporate subscribers (limited companies, LLPs) with an opt-out; "
        "sole traders and partnerships need consent.",
        ("co.uk", "org.uk", "ltd.uk", "plc.uk", "uk"),
    ),
    _market(
        "IE",
        "Ireland",
        "uk_ie",
        "Europe/Dublin",
        "caution",
        "Corporate subscribers can be emailed with an opt-out; sole traders and partnerships "
        "need consent.",
    ),
    _market(
        "US",
        "United States",
        "north_america",
        "America/New_York",
        "standard",
        "CAN-SPAM allows cold B2B email with honest headers and subject, a postal address and "
        "an opt-out honoured within 10 business days.",
    ),
    _market(
        "CA",
        "Canada",
        "north_america",
        "America/Toronto",
        "caution",
        "CASL implies consent only for conspicuously published addresses when the message is "
        "relevant to the role; include identification and an unsubscribe.",
    ),
    _market(
        "AU",
        "Australia",
        "apac",
        "Australia/Sydney",
        "caution",
        "The Spam Act allows inferred consent for a conspicuously published business address "
        "when the message relates to their role; identify yourself and include an unsubscribe.",
        ("com.au", "net.au", "org.au", "au"),
    ),
    _market(
        "NZ",
        "New Zealand",
        "apac",
        "Pacific/Auckland",
        "caution",
        "Inferred consent applies to a published business address when the message is relevant "
        "to the business; include an unsubscribe.",
        ("co.nz", "nz"),
    ),
    _market(
        "SG",
        "Singapore",
        "apac",
        "Asia/Singapore",
        "caution",
        "The Spam Control Act expects an <ADV> label in the subject and a working unsubscribe "
        "for unsolicited commercial email.",
        ("com.sg", "sg"),
    ),
    _market(
        "AE",
        "United Arab Emirates",
        "middle_east",
        "Asia/Dubai",
        "caution",
        "Keep cold email to relevant company addresses, identify yourself and honour opt-outs "
        "promptly.",
    ),
    _market(
        "SA",
        "Saudi Arabia",
        "middle_east",
        "Asia/Riyadh",
        "consent",
        "Marketing email usually needs the recipient's prior consent under the anti-spam rules "
        "and the Personal Data Protection Law, so make the first touch through the contact "
        "form, the listing platform's inbox or a phone call and email once they opt in.",
        ("com.sa", "sa"),
    ),
    _market(
        "QA",
        "Qatar",
        "middle_east",
        "Asia/Qatar",
        "caution",
        "Keep cold email to published company addresses with a clear sender identity and an "
        "opt-out honoured at once, because the data-protection law expects consent before "
        "marketing to individuals.",
        ("com.qa", "qa"),
    ),
    _market(
        "KW",
        "Kuwait",
        "middle_east",
        "Asia/Kuwait",
        "caution",
        "Keep cold email to published company addresses, identify yourself and honour opt-outs "
        "promptly, because the telecom regulator's data-privacy rules expect consent before "
        "marketing to individuals.",
        ("com.kw", "kw"),
    ),
    _market(
        "BH",
        "Bahrain",
        "middle_east",
        "Asia/Bahrain",
        "caution",
        "Keep cold email to published company addresses with a clear opt-out, because the "
        "Personal Data Protection Law gives individuals the right to refuse direct marketing.",
        ("com.bh", "bh"),
    ),
    _market(
        "OM",
        "Oman",
        "middle_east",
        "Asia/Muscat",
        "caution",
        "Keep cold email to published company addresses, identify yourself and honour opt-outs "
        "promptly, because the Personal Data Protection Law expects consent before marketing "
        "to individuals.",
        ("com.om", "om"),
    ),
    _market(
        "DE",
        "Germany",
        "dach",
        "Europe/Berlin",
        "consent",
        f"UWG §7 requires prior consent for advertising email, even B2B. {_CONSENT_FIRST}",
    ),
    _market(
        "AT",
        "Austria",
        "dach",
        "Europe/Vienna",
        "consent",
        f"TKG §174 requires prior consent for advertising email, even B2B. {_CONSENT_FIRST}",
    ),
    _market(
        "CH",
        "Switzerland",
        "dach",
        "Europe/Zurich",
        "consent",
        "UWG art. 3 lit. o treats unsolicited mass advertising email as unfair without "
        f"consent. {_CONSENT_FIRST}",
    ),
    _market("NL", "Netherlands", "benelux", "Europe/Amsterdam", "caution", _LEGAL_PERSONS),
    _market("BE", "Belgium", "benelux", "Europe/Brussels", "caution", _LEGAL_PERSONS),
    _market("LU", "Luxembourg", "benelux", "Europe/Luxembourg", "caution", _LEGAL_PERSONS),
    _market(
        "FR",
        "France",
        "france",
        "Europe/Paris",
        "standard",
        "The CNIL allows cold B2B email when the offer is relevant to the recipient’s job, "
        "with a clear opt-out in every message.",
    ),
    _market(
        "ES",
        "Spain",
        "southern_europe",
        "Europe/Madrid",
        "consent",
        f"LSSI art. 21 requires prior consent for commercial email, even B2B. {_CONSENT_FIRST}",
    ),
    _market("PT", "Portugal", "southern_europe", "Europe/Lisbon", "caution", _LEGAL_PERSONS),
    _market(
        "IT",
        "Italy",
        "southern_europe",
        "Europe/Rome",
        "consent",
        f"The Privacy Code requires prior consent for marketing email, even B2B. {_CONSENT_FIRST}",
    ),
    _market("MT", "Malta", "southern_europe", "Europe/Malta", "caution", _LEGAL_PERSONS),
    _market("CY", "Cyprus", "southern_europe", "Asia/Nicosia", "caution", _LEGAL_PERSONS),
    _market(
        "GR",
        "Greece",
        "southern_europe",
        "Europe/Athens",
        "consent",
        f"Prior consent is usually required for marketing email, even B2B. {_CONSENT_FIRST}",
        ("gr", "com.gr"),
    ),
    _market(
        "DK",
        "Denmark",
        "nordics",
        "Europe/Copenhagen",
        "consent",
        "The Marketing Practices Act requires prior consent for advertising email, even B2B. "
        f"{_CONSENT_FIRST}",
    ),
    _market("SE", "Sweden", "nordics", "Europe/Stockholm", "caution", _LEGAL_PERSONS),
    _market("NO", "Norway", "nordics", "Europe/Oslo", "caution", _LEGAL_PERSONS),
    _market("FI", "Finland", "nordics", "Europe/Helsinki", "caution", _LEGAL_PERSONS),
    _market("IS", "Iceland", "nordics", "Atlantic/Reykjavik", "caution", _LEGAL_PERSONS),
    _market("EE", "Estonia", "baltics", "Europe/Tallinn", "caution", _LEGAL_PERSONS),
    _market("LV", "Latvia", "baltics", "Europe/Riga", "consent", _CONSENT_USUAL),
    _market("LT", "Lithuania", "baltics", "Europe/Vilnius", "consent", _CONSENT_USUAL),
    *(
        _market(code, name, "central_eastern_europe", time_zone, "consent", _CONSENT_USUAL)
        for code, name, time_zone in (
            ("PL", "Poland", "Europe/Warsaw"),
            ("CZ", "Czechia", "Europe/Prague"),
            ("SK", "Slovakia", "Europe/Bratislava"),
            ("HU", "Hungary", "Europe/Budapest"),
            ("SI", "Slovenia", "Europe/Ljubljana"),
            ("HR", "Croatia", "Europe/Zagreb"),
            ("RO", "Romania", "Europe/Bucharest"),
            ("BG", "Bulgaria", "Europe/Sofia"),
        )
    ),
    # Holiday markets of the OTAs in Asia. The level and note are the international default,
    # so listing them changes no decision; it gives each its time zone for the send window.
    *(
        _market(code, name, "asia_pacific", time_zone, "caution", _RELEVANT_COMPANY, tlds)
        for code, name, time_zone, tlds in (
            ("ID", "Indonesia", "Asia/Jakarta", ("co.id", "id")),
            ("TH", "Thailand", "Asia/Bangkok", ("co.th", "th")),
            ("MY", "Malaysia", "Asia/Kuala_Lumpur", ("com.my", "my")),
            ("PH", "Philippines", "Asia/Manila", ("com.ph", "ph")),
            ("IN", "India", "Asia/Kolkata", ("co.in", "in")),
            ("LK", "Sri Lanka", "Asia/Colombo", ("lk",)),
            ("MV", "Maldives", "Indian/Maldives", ("mv",)),
        )
    ),
    # Opt-in regimes: advertising email needs the recipient's prior consent.
    *(
        _market(code, name, "asia_pacific", time_zone, "consent", _CONSENT_USUAL, tlds)
        for code, name, time_zone, tlds in (
            ("JP", "Japan", "Asia/Tokyo", ("co.jp", "jp")),
            ("KR", "South Korea", "Asia/Seoul", ("co.kr", "kr")),
            ("CN", "China", "Asia/Shanghai", ("com.cn", "cn")),
            ("VN", "Vietnam", "Asia/Ho_Chi_Minh", ("com.vn", "vn")),
        )
    ),
)

INTERNATIONAL: Market = _market(
    "XX",
    "International",
    "international",
    "UTC",
    "caution",
    "The country is unknown: keep the message relevant to their role, identify yourself and "
    "include a clear opt-out.",
    (),
)

# Local weekend (0 = Monday) where it is not Saturday and Sunday. The send window never opens
# on these days, whatever ``outreach.send_weekdays`` says: a Friday email in Riyadh or Doha is
# a weekend email.
LOCAL_WEEKEND: dict[str, frozenset[int]] = dict.fromkeys(
    ("SA", "QA", "KW", "BH", "OM"), frozenset({4, 5})
)

_BY_CODE: dict[str, Market] = {market.code: market for market in MARKETS}

# Longest suffix first so ``co.uk`` wins over ``uk`` and ``com.au`` over ``au``.
_TLD_INDEX: tuple[tuple[str, str], ...] = tuple(
    sorted(
        ((tld, market.code) for market in MARKETS for tld in market.tlds),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)


def market_for(code: str | None) -> Market | None:
    if not code:
        return None
    return _BY_CODE.get(code.strip().upper())


def infer_country_from_host(host: str | None) -> str | None:
    """Country code suggested by a host's TLD. Generic TLDs (com, net, org, io, eu, ...) say
    nothing about the country and give None."""
    if not host:
        return None
    clean = host.strip().lower().rstrip(".")
    if not clean:
        return None
    for tld, code in _TLD_INDEX:
        if clean == tld or clean.endswith(f".{tld}"):
            return code
    return None


def resolve_market(country_code: str | None, *hosts: str | None) -> Market | None:
    """The market of a property: its own country when listed, otherwise the first host whose
    TLD names a listed country, otherwise None."""
    market = market_for(country_code)
    if market is not None:
        return market
    for host in hosts:
        market = market_for(infer_country_from_host(host))
        if market is not None:
            return market
    return None


def market_place(market: Market) -> str:
    """For copy: 'the United Kingdom', 'the Netherlands', but 'Germany'."""
    return (
        f"the {market.name}" if market.name.startswith(("United ", "Netherlands")) else market.name
    )
