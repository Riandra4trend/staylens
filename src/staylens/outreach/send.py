"""Drafting, sending and opt-outs: the rules that keep outreach reviewed and rare.

Drafting creates at most one message per property and never one for a property that was
already contacted or opted out. An address is only chosen when it is not suppressed, its
domain is not known to lack a mail server, compliance allows it, and no other property's
message already goes to it, so a manager of five villas gets one email, not five. When no
address may be emailed, the draft is a short message for the listing platform's inbox or the
website's contact form, which a person sends by hand (``assist``).

Sending re-checks every guard, because days can pass between approval and the run: someone
may have opted out, the market level may have been overridden, the preview may be gone.
What a failed guard does depends on whether waiting can fix it:

* It cannot (opted out, suppressed, already contacted, compliance refuses): the message is
  marked ``skipped`` with the reason, so it is not examined again.
* It can (per-domain cap, closed send window, preview not answering): the message stays
  approved for a later run and the report says why it was held back. The window is local to
  each recipient, so a closed window in Doha does not hold back an email to New York; when the
  window held anything back the run still ends with a ``stopped_reason``.
* It concerns the whole run (incomplete sender identity, the rolling 24-hour cap, the
  ``limit``, a transient provider failure): the run stops cleanly with a ``stopped_reason``.

A permanent provider failure marks the message failed and suppresses the address as
``bounced``; the property can then be drafted again for another address.

The List-Unsubscribe header is rebuilt at send time (messages do not store headers), so no
edit made during review can remove it.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from staylens.config import AppConfig, OutreachConfig
from staylens.errors import MailerError
from staylens.outreach.compliance import decide
from staylens.outreach.compose import compose_chat, compose_email, standard_headers
from staylens.outreach.markets import LOCAL_WEEKEND, resolve_market
from staylens.reasoning.engine import ReasoningEngine
from staylens.schemas.common import utcnow
from staylens.schemas.leads import Contact, LeadRecord, Listing
from staylens.schemas.outreach import (
    Channel,
    ComplianceDecision,
    Mailer,
    Market,
    MessageStatus,
    OutgoingEmail,
    OutreachMessage,
)
from staylens.storage.db import Registry

log = logging.getLogger(__name__)

OTA_SOURCES = frozenset({"agoda", "booking", "airbnb"})
BOUNCED = "bounced"
_CLOSED_STAGES = frozenset({"contacted", "replied", "won", "lost"})
_LIVE_STATUSES: tuple[MessageStatus, ...] = ("draft", "approved", "sent")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


@dataclass(frozen=True)
class DraftOutcome:
    message: OutreachMessage | None
    reason: str


def footer_intact(body_text: str, cfg: AppConfig) -> bool:
    """True when a (possibly hand-edited) body still names the sender's current postal address
    and tells the reader how to unsubscribe."""
    return "unsubscribe" in body_text.lower() and cfg.sender.postal_address.strip() in body_text


def _reopen(db: Registry, lead: LeadRecord) -> None:
    """A property whose only message was dropped is no longer 'drafted': back to 'published',
    so the next draft run can try another address or channel."""
    if lead.stage == "drafted":
        db.set_stage(lead.lead_id, "published")


@dataclass
class SendReport:
    """``skipped`` maps a message id to why it was not sent, whether it was dropped for good,
    held for a later run or refused by the provider (those ids are also in ``failed``)."""

    sent: list[int] = field(default_factory=list)
    skipped: dict[int, str] = field(default_factory=dict)
    failed: list[int] = field(default_factory=list)
    stopped_reason: str | None = None


# ---------------------------------------------------------------- shared rules


def website_host(listing: Listing) -> str | None:
    if not listing.website:
        return None
    url = listing.website if "//" in listing.website else f"//{listing.website}"
    return urlsplit(url).hostname


def market_of(lead: LeadRecord, contact: Contact) -> Market | None:
    listing = lead.listing
    return resolve_market(listing.country_code, contact.domain, website_host(listing))


def window_closed_reason(market: Market | None, cfg: OutreachConfig, now: datetime) -> str | None:
    """Why ``now`` is outside the recipient's send window, or None when it is open. The window
    is judged in the market's time zone (UTC when the market is unknown) and never opens on
    the market's local weekend."""
    zone_name = market.time_zone if market is not None else "UTC"
    local = now.astimezone(ZoneInfo(zone_name))
    when = f"{_WEEKDAYS[local.weekday()]} {local:%H:%M} in {zone_name}"
    weekend = LOCAL_WEEKEND.get(market.code, frozenset()) if market is not None else frozenset()
    if local.weekday() not in cfg.send_weekdays or local.weekday() in weekend:
        return f"outside the send days: it is {when}"
    if not cfg.send_window_start <= local.hour < cfg.send_window_end:
        return (
            f"outside the send window {cfg.send_window_start:02d}:00-"
            f"{cfg.send_window_end:02d}:00: it is {when}"
        )
    return None


def _address_taken(db: Registry, address: str, lead_id: str) -> bool:
    """True when another property's draft, approved or sent message already uses ``address``."""
    marks = ",".join("?" for _ in _LIVE_STATUSES)
    return bool(
        db.query(
            f"SELECT 1 FROM messages WHERE lower(to_address)=? AND lead_id<>? "
            f"AND status IN ({marks}) LIMIT 1",
            (address.lower(), lead_id, *_LIVE_STATUSES),
        )
    )


# ---------------------------------------------------------------- drafting


def _pick_contact(
    db: Registry, lead: LeadRecord, cfg: AppConfig
) -> tuple[tuple[Contact, ComplianceDecision] | None, list[str], ComplianceDecision | None]:
    """(chosen contact and its decision, why each other one was passed over, the first
    refusing compliance decision)."""
    passed_over: list[str] = []
    refusal: ComplianceDecision | None = None
    for contact in db.contacts_for(lead.lead_id):
        suppressed = db.suppression_reason(contact.email)
        if suppressed is not None:
            passed_over.append(f"{contact.email} is suppressed ({suppressed})")
            continue
        if contact.mx_ok is False:
            passed_over.append(f"{contact.email}: its domain has no mail server")
            continue
        if _address_taken(db, contact.email, lead.lead_id):
            passed_over.append(f"{contact.email} already gets a message about another property")
            continue
        decision = decide(
            market_of(lead, contact), contact, lead.consent, cfg.outreach.market_overrides
        )
        if not decision.can_email:
            refusal = refusal or decision
            passed_over.append(f"{contact.email}: {decision.reason}")
            continue
        return (contact, decision), passed_over, refusal
    return None, passed_over, refusal


def draft_for_lead(
    db: Registry, lead: LeadRecord, cfg: AppConfig, engine: ReasoningEngine | None
) -> DraftOutcome:
    lead_id = lead.lead_id
    if lead.consent == "declined" or lead.stage == "opted_out":
        return DraftOutcome(None, "the property opted out")
    live = [m for s in _LIVE_STATUSES for m in db.list_messages(status=s, lead_id=lead_id)]
    # After a hand-sent first touch the owner may opt in; that property then gets one email.
    opted_in = lead.consent == "granted"
    manual_before = opted_in and any(
        m.channel != "email" for m in db.list_messages(lead_id=lead_id)
    )
    if opted_in:
        if lead.stage in ("won", "lost"):
            return DraftOutcome(None, f"the property is already {lead.stage}")
        live = [m for m in live if m.channel == "email"]
    elif lead.stage in _CLOSED_STAGES or db.was_contacted(lead_id):
        return DraftOutcome(None, "the property was already contacted")
    if live:
        return DraftOutcome(None, f"message #{live[0].id} already exists ({live[0].status})")
    missing = cfg.sender.missing()
    if missing:
        return DraftOutcome(
            None,
            "sender identity incomplete: set " + ", ".join(f"sender.{name}" for name in missing),
        )
    preview = db.get_preview(lead_id)
    if preview is None or preview.published_at is None:
        return DraftOutcome(None, "no published preview page yet")
    if preview.expires_at <= utcnow():
        return DraftOutcome(None, f"the preview page expired on {preview.expires_at:%Y-%m-%d}")

    chosen, passed_over, refusal = _pick_contact(db, lead, cfg)
    channel: Channel
    if chosen is not None:
        contact, decision = chosen
        draft = compose_email(lead, contact, preview.url, cfg, engine)
        message = OutreachMessage(
            lead_id=lead_id,
            channel="email",
            to_address=contact.email,
            subject=draft.subject,
            body_text=draft.text,
            body_html=draft.html,
            compliance=decision,
            preview_url=preview.url,
        )
        reason = f"email to {contact.email}: {decision.reason}"
        for status in ("draft", "approved"):
            for pending in db.list_messages(status=status, lead_id=lead_id):
                assert pending.id is not None
                db.update_message(
                    pending.id, status="skipped", error="replaced by an email after the opt-in"
                )
    else:
        why = "; ".join(passed_over) if passed_over else "no email address is known"
        if manual_before:
            return DraftOutcome(None, f"they opted in, but no address can be emailed: {why}")
        if lead.listing.source in OTA_SOURCES:
            channel = "ota_chat"
        elif lead.listing.website:
            channel = "contact_form"
        else:
            return DraftOutcome(
                None, f"no address may be emailed ({why}) and there is no website to write to"
            )
        message = OutreachMessage(
            lead_id=lead_id,
            channel=channel,
            body_text=compose_chat(lead, preview.url, cfg),
            compliance=refusal,
            preview_url=preview.url,
        )
        reason = f"{channel} message, because no address may be emailed: {why}"
    message = message.model_copy(update={"id": db.add_message(message)})
    db.set_stage(lead_id, "drafted")
    db.add_event(lead_id, "drafted", {"message_id": message.id, "channel": message.channel})
    return DraftOutcome(message, reason)


def _already_emailed(db: Registry, lead: LeadRecord, address: str) -> bool:
    """One message per property. A hand-sent first touch counts, except for a property that
    opted in afterwards: there only an earlier email counts. An address that already received
    an email through any property always counts."""
    if lead.consent != "granted":
        return db.was_contacted(lead.lead_id, address=address)
    if db.list_messages(lead_id=lead.lead_id, channel="email", status="sent"):
        return True
    return bool(
        db.query(
            "SELECT 1 FROM messages WHERE channel='email' AND status='sent' "
            "AND lower(to_address)=? LIMIT 1",
            (address,),
        )
    )


# ---------------------------------------------------------------- sending


def _contact_for(db: Registry, message: OutreachMessage, address: str) -> Contact:
    """The stored contact behind a message; an address edited during review, or one that
    enrichment dropped since, is judged as an address of unknown kind."""
    for contact in db.contacts_for(message.lead_id):
        if contact.email == address.strip().lower():
            return contact
    return Contact(email=address, origin="manual")


def send_approved(
    db: Registry,
    cfg: AppConfig,
    mailer: Mailer,
    *,
    limit: int | None = None,
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    url_ok: Callable[[str], bool],
) -> SendReport:
    report = SendReport()
    missing = cfg.sender.missing()
    if missing:
        report.stopped_reason = "sender identity incomplete: set " + ", ".join(
            f"sender.{name}" for name in missing
        )
        return report
    out = cfg.outreach
    sendable: set[MessageStatus] = {"approved"} if out.require_approval else {"approved", "draft"}
    queue = [m for m in db.list_messages(channel="email") if m.status in sendable]
    held_by_window = 0

    for message in queue:
        assert message.id is not None
        message_id = message.id

        def drop(reason: str, message: OutreachMessage = message) -> None:
            assert message.id is not None
            db.update_message(message.id, status="skipped", error=reason)
            db.add_event(message.lead_id, "message_skipped", {"id": message.id, "reason": reason})
            report.skipped[message.id] = reason

        def hold(reason: str, message: OutreachMessage = message) -> None:
            assert message.id is not None
            report.skipped[message.id] = f"{reason}; it stays queued"

        lead = db.get_lead(message.lead_id)
        address = (message.to_address or "").strip().lower()
        if lead is None or not address or not message.subject:
            drop("the message has no recipient, no subject or no property")
            continue
        if lead.consent == "declined" or lead.stage == "opted_out":
            drop("the property opted out")
            continue
        suppressed = db.suppression_reason(address)
        if suppressed is not None:
            drop(f"{address} is on the suppression list ({suppressed})")
            _reopen(db, lead)
            continue
        if _already_emailed(db, lead, address):
            drop("the property or this address was already contacted")
            _reopen(db, lead)
            continue
        contact = _contact_for(db, message, address)
        market = market_of(lead, contact)
        decision = decide(market, contact, lead.consent, out.market_overrides)
        if not decision.can_email:
            drop(f"compliance no longer allows it: {decision.reason}")
            _reopen(db, lead)
            continue
        if not footer_intact(message.body_text, cfg):
            hold(
                "the body does not carry the current postal address and the unsubscribe "
                "instruction; edit or redraft it"
            )
            continue

        current = now()
        since = current - timedelta(hours=24)
        if db.sent_count_since(since) >= out.daily_limit:
            report.stopped_reason = (
                f"daily limit reached: {out.daily_limit} emails in the last 24 hours"
            )
            break
        if limit is not None and len(report.sent) >= limit:
            report.stopped_reason = f"run limit reached: {limit} emails"
            break
        if db.sent_count_since(since, domain=contact.domain) >= out.per_domain_daily_limit:
            hold(
                f"per-domain limit reached: {out.per_domain_daily_limit} email(s) to "
                f"{contact.domain} in the last 24 hours"
            )
            continue
        closed = window_closed_reason(market, out, current)
        if closed is not None:
            held_by_window += 1
            hold(closed)
            continue
        if not message.preview_url or not url_ok(message.preview_url):
            hold(f"the preview page does not answer: {message.preview_url or 'no URL stored'}")
            continue

        if report.sent:
            sleep(random.uniform(out.min_delay_s, out.max_delay_s))
        email = OutgoingEmail(
            to=address,
            subject=message.subject,
            text=message.body_text,
            html=message.body_html,
            reply_to=cfg.sender.reply_to.strip() or None,
            headers=standard_headers(cfg),
        )
        try:
            result = mailer.send(email)
        except MailerError as exc:
            if not exc.permanent:
                db.update_message(message_id, error=str(exc))
                report.stopped_reason = f"the mail provider failed, try again later: {exc}"
                break
            db.update_message(message_id, status="failed", error=str(exc))
            db.suppress(address, BOUNCED)
            _reopen(db, lead)
            report.skipped[message_id] = f"refused for good, {address} is now suppressed: {exc}"
            report.failed.append(message_id)
            db.add_event(lead.lead_id, "email_failed", {"id": message_id, "error": str(exc)})
            continue
        sent_at = now().astimezone(UTC)
        db.update_message(
            message_id,
            status="sent",
            sent_at=sent_at,
            provider_id=result.provider_id,
            compliance=decision,
            error=None,
        )
        db.add_event(
            lead.lead_id,
            "email_sent",
            {
                "id": message_id,
                "to": address,
                "provider": result.provider,
                "provider_id": result.provider_id,
                "detail": result.detail,
            },
        )
        db.set_stage(lead.lead_id, "contacted")
        report.sent.append(message_id)

    if report.stopped_reason is None and held_by_window:
        report.stopped_reason = (
            f"send window closed for {held_by_window} message(s); they stay queued for a later run"
        )
    return report


# ---------------------------------------------------------------- opt-outs


def record_opt_out(db: Registry, address: str, reason: str = "opted out") -> list[str]:
    """Never contact ``address`` again (``@example.com`` covers a whole domain). Every property
    reached through it is marked opted out and its unsent messages are skipped. Returns the
    affected lead ids."""
    address = address.strip().lower()
    db.suppress(address, reason)
    pattern = f"%{address}" if address.startswith("@") else address
    rows = db.query(
        "SELECT lead_id FROM contacts WHERE lower(email) LIKE ? ESCAPE '\\' "
        "UNION SELECT lead_id FROM messages WHERE lower(to_address) LIKE ? ESCAPE '\\'",
        (_like(pattern), _like(pattern)),
    )
    lead_ids = sorted(str(row["lead_id"]) for row in rows)
    for lead_id in lead_ids:
        db.set_consent(lead_id, "declined")
        db.set_stage(lead_id, "opted_out")
        for status in ("draft", "approved"):
            for message in db.list_messages(status=status, lead_id=lead_id):
                assert message.id is not None
                db.update_message(message.id, status="skipped", error=reason)
        db.add_event(lead_id, "opted_out", {"address": address, "reason": reason})
    return lead_ids


def _like(pattern: str) -> str:
    """Escape LIKE wildcards in an address, keeping a leading ``%`` for domain patterns."""
    head, body = ("%", pattern[1:]) if pattern.startswith("%") else ("", pattern)
    return head + body.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
