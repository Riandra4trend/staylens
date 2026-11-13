"""May this address receive a cold email? Guidance for the seller, not legal advice.

The recipient's own answer always wins over the market default: a recorded opt-out blocks
email everywhere, a recorded opt-in allows it everywhere.

The reference tool separates companies from sole traders using a legal-entity lookup. Here the
only evidence is the address itself, so ``caution`` markets draw the same line on the kind of
address: a generic one (info@, reservations@) is a company address, a named one (a person's
mailbox) is treated like an individual and is not emailed cold.

An unknown country is handled as ``caution`` under the international fallback, so a named
address with no known market is not emailed either. ``overrides`` (``outreach.market_overrides``,
keyed by country code, ``XX`` for the fallback) replaces a level with the operator's own legal
assessment; the decision says so, so a reviewer can tell a default from an override.
"""

from __future__ import annotations

from staylens.outreach.markets import INTERNATIONAL, market_place
from staylens.schemas.leads import Contact
from staylens.schemas.outreach import ComplianceDecision, ComplianceLevel, ConsentState, Market


def decide(
    market: Market | None,
    contact: Contact,
    consent: ConsentState,
    overrides: dict[str, ComplianceLevel],
) -> ComplianceDecision:
    target = market or INTERNATIONAL
    override = {code.strip().upper(): level for code, level in overrides.items()}.get(target.code)
    level: ComplianceLevel = override or target.compliance
    overridden = override is not None and override != target.compliance
    note = target.compliance_note
    if overridden:
        note = (
            f"Level set to '{level}' by outreach.market_overrides (your own legal assessment). "
            f"Default guidance for '{target.compliance}': {note}"
        )

    def decision(can_email: bool, reason: str) -> ComplianceDecision:
        return ComplianceDecision(
            market_code=target.code, level=level, note=note, can_email=can_email, reason=reason
        )

    if consent == "declined":
        return decision(False, "They opted out, so do not email them again.")
    if consent == "granted":
        return decision(True, "They agreed to hear from us, so email is fine.")

    place = market_place(target) if market is not None else "an unknown country"
    suffix = (
        f" (outreach.market_overrides sets {target.code} to '{level}'; "
        f"the default is '{target.compliance}'.)"
        if overridden
        else ""
    )
    if level == "standard":
        return decision(
            True,
            f"Cold B2B email is allowed in {place} with honest headers and an opt-out.{suffix}",
        )
    if level == "consent":
        return decision(
            False,
            f"{place[0].upper()}{place[1:]} usually requires prior consent for B2B email, so "
            "start with the contact form, the listing platform's inbox or a phone call."
            f"{suffix}",
        )
    if contact.kind == "named":
        where = f"in {place}" if market is not None else "where the country is unknown"
        return decision(
            False,
            f"{contact.email} looks like a named person's address, and {where} individuals "
            f"and sole traders need consent before cold email.{suffix}",
        )
    if market is None:
        return decision(
            True,
            "The country is unknown, so keep the email relevant to their role with a clear "
            f"opt-out.{suffix}",
        )
    if contact.kind == "generic":
        return decision(
            True,
            "It is a generic company address, so email with an opt-out is acceptable in "
            f"{place}.{suffix}",
        )
    return decision(
        True,
        "Email is acceptable for a company address with an opt-out; confirm it does not belong "
        f"to a named individual, who would need consent in {place}.{suffix}",
    )
