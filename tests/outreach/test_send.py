from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from staylens.config import AppConfig
from staylens.errors import MailerError
from staylens.outreach.markets import market_for
from staylens.outreach.send import (
    SendReport,
    draft_for_lead,
    record_opt_out,
    send_approved,
    window_closed_reason,
)
from staylens.schemas.leads import Contact, LeadRecord
from staylens.schemas.outreach import OutreachMessage
from staylens.storage.db import Registry

# Tuesday 10 March 2026, 15:00 UTC = 11:00 in New York (the default test market is US).
OPEN = datetime(2026, 3, 10, 15, 0, tzinfo=UTC)
UNSUBSCRIBE = "<mailto:hello@lumenstay.example?subject=unsubscribe>"

Lead = Callable[..., LeadRecord]
Cfg = Callable[..., AppConfig]


def generic(address: str, score: int = 80) -> Contact:
    return Contact(email=address, kind="generic", score=score)


def fresh(db: Registry, lead: LeadRecord) -> LeadRecord:
    found = db.get_lead(lead.lead_id)
    assert found is not None
    return found


def message_of(db: Registry, message: OutreachMessage | None) -> OutreachMessage:
    assert message is not None and message.id is not None
    found = db.get_message(message.id)
    assert found is not None
    return found


class Run:
    """Drives send_approved with an injected clock, sleep and reachability check."""

    def __init__(self, db: Registry, mailer: Any) -> None:
        self.db = db
        self.mailer = mailer
        self.sleeps: list[float] = []
        self.checked: list[str] = []
        self.unreachable: set[str] = set()

    def __call__(self, cfg: AppConfig, at: datetime = OPEN, limit: int | None = None) -> SendReport:
        def url_ok(url: str) -> bool:
            self.checked.append(url)
            return url not in self.unreachable

        return send_approved(
            self.db,
            cfg,
            self.mailer,
            limit=limit,
            now=lambda: at,
            sleep=self.sleeps.append,
            url_ok=url_ok,
        )


@pytest.fixture
def run(db: Registry, mailer: Any) -> Run:
    return Run(db, mailer)


@pytest.fixture
def queue(
    db: Registry, cfg: AppConfig, make_lead: Lead, approve: Callable[[OutreachMessage], None]
) -> Callable[..., OutreachMessage]:
    """Store a lead, draft its message and approve it."""

    def build(source_id: str = "1", **lead_kwargs: Any) -> OutreachMessage:
        lead = make_lead(source_id, **lead_kwargs)
        outcome = draft_for_lead(db, lead, cfg, None)
        assert outcome.message is not None, outcome.reason
        approve(outcome.message)
        return outcome.message

    return build


# ---------------------------------------------------------------- drafting


def test_draft_is_an_email_to_the_best_contact_with_its_compliance_decision(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    lead = make_lead(
        contacts=(generic("info@villa.example", 60), generic("reservations@villa.example", 90))
    )
    outcome = draft_for_lead(db, lead, cfg, None)

    message = message_of(db, outcome.message)
    assert (message.channel, message.status) == ("email", "draft")
    assert message.to_address == "reservations@villa.example"
    assert message.subject and "Villa Amara" in message.subject
    assert message.preview_url and message.preview_url in message.body_text
    assert message.body_html is not None
    assert message.compliance is not None
    assert (message.compliance.market_code, message.compliance.can_email) == ("US", True)
    assert fresh(db, lead).stage == "drafted"


def test_only_one_draft_per_lead(db: Registry, cfg: AppConfig, make_lead: Lead) -> None:
    lead = make_lead()
    first = draft_for_lead(db, lead, cfg, None)
    again = draft_for_lead(db, fresh(db, lead), cfg, None)
    assert first.message is not None
    assert again.message is None and "already exists (draft)" in again.reason
    assert len(db.list_messages(lead_id=lead.lead_id)) == 1


@pytest.mark.parametrize(
    ("status", "blocked"),
    [("approved", True), ("sent", True), ("skipped", False), ("failed", False)],
)
def test_existing_message_blocks_a_new_draft_unless_it_was_dropped(
    db: Registry, cfg: AppConfig, make_lead: Lead, status: str, blocked: bool
) -> None:
    lead = make_lead()
    first = draft_for_lead(db, lead, cfg, None).message
    assert first is not None and first.id is not None
    db.update_message(first.id, status=status)
    again = draft_for_lead(db, fresh(db, lead), cfg, None)
    assert (again.message is None) is blocked


@pytest.mark.parametrize(
    ("preview", "words"),
    [
        ("none", "no published preview"),
        ("unpublished", "no published preview"),
        ("expired", "expired"),
    ],
)
def test_no_draft_without_a_live_preview(
    db: Registry, cfg: AppConfig, make_lead: Lead, preview: str, words: str
) -> None:
    lead = make_lead(preview=preview)
    outcome = draft_for_lead(db, lead, cfg, None)
    assert outcome.message is None and words in outcome.reason
    assert db.list_messages() == []
    assert fresh(db, lead).stage == "published"


def test_no_draft_without_a_complete_sender_identity(
    db: Registry, make_cfg: Cfg, make_lead: Lead
) -> None:
    outcome = draft_for_lead(db, make_lead(), make_cfg(sender={"postal_address": ""}), None)
    assert outcome.message is None and "sender.postal_address" in outcome.reason


def test_unusable_contacts_are_passed_over_for_the_next_best(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    db.suppress("owner@villa.example", "opted out")
    lead = make_lead(
        country="AE",
        contacts=(
            generic("owner@villa.example", 99),
            Contact(email="sales@nomx.example", kind="generic", score=95, mx_ok=False),
            Contact(email="maria.rossi@villa.example", kind="named", score=90),
            generic("info@villa.example", 40),
        ),
    )
    message = draft_for_lead(db, lead, cfg, None).message
    assert message is not None and message.to_address == "info@villa.example"


def test_consent_market_gets_a_hand_sent_message_instead_of_an_email(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    website = make_lead("1", country="SA")
    ota = make_lead("2", country="SA", source="airbnb")
    nowhere = make_lead("3", country="SA", website=None)

    form = draft_for_lead(db, website, cfg, None)
    assert form.message is not None
    assert (form.message.channel, form.message.to_address) == ("contact_form", None)
    assert len(form.message.body_text) < 600
    assert form.message.compliance is not None and form.message.compliance.level == "consent"
    assert "Saudi Arabia usually requires prior consent" in form.reason

    chat = draft_for_lead(db, ota, cfg, None)
    assert chat.message is not None and chat.message.channel == "ota_chat"

    none = draft_for_lead(db, nowhere, cfg, None)
    assert none.message is None and "no website" in none.reason
    assert fresh(db, nowhere).stage == "published"


def test_market_override_turns_a_consent_market_into_an_email_draft(
    db: Registry, make_cfg: Cfg, make_lead: Lead
) -> None:
    cfg = make_cfg(outreach={"market_overrides": {"SA": "caution"}})
    message = draft_for_lead(db, make_lead(country="SA"), cfg, None).message
    assert message is not None and message.channel == "email"
    assert message.compliance is not None and "market_overrides" in message.compliance.reason


def test_market_falls_back_to_the_contact_domain_then_the_website(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    by_domain = make_lead("1", country=None, contacts=(generic("info@villa.de"),))
    by_website = make_lead(
        "2", country=None, website="https://www.villa.es/", contacts=(generic("villa@gmail.com"),)
    )
    for lead, code in ((by_domain, "DE"), (by_website, "ES")):
        message = draft_for_lead(db, lead, cfg, None).message
        assert message is not None and message.channel == "contact_form"
        assert message.compliance is not None and message.compliance.market_code == code


def test_a_manager_of_two_properties_gets_one_email(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    shared = (generic("bookings@manager.example"),)
    first = draft_for_lead(db, make_lead("1", contacts=shared), cfg, None).message
    second = draft_for_lead(db, make_lead("2", contacts=shared), cfg, None)
    assert first is not None and first.channel == "email"
    assert second.message is not None and second.message.channel == "contact_form"
    assert "another property" in second.reason


def test_no_draft_for_a_contacted_property(db: Registry, cfg: AppConfig, make_lead: Lead) -> None:
    for stage in ("contacted", "replied", "won", "lost"):
        lead = make_lead(stage, stage=stage)
        outcome = draft_for_lead(db, lead, cfg, None)
        assert outcome.message is None and "already contacted" in outcome.reason


# ---------------------------------------------------------------- opt-outs and opt-ins


def test_opt_out_suppresses_marks_the_leads_and_blocks_future_drafts(
    db: Registry, cfg: AppConfig, make_lead: Lead, approve: Callable[[OutreachMessage], None]
) -> None:
    shared = (generic("bookings@manager.example"),)
    drafted = make_lead("1", contacts=shared)
    later = make_lead("2", contacts=shared)
    other = make_lead("3")
    pending = draft_for_lead(db, drafted, cfg, None).message
    assert pending is not None
    approve(pending)

    affected = record_opt_out(db, " Bookings@Manager.example ")

    assert affected == sorted([drafted.lead_id, later.lead_id])
    assert db.suppression_reason("bookings@manager.example") == "opted out"
    for lead in (drafted, later):
        now = fresh(db, lead)
        assert (now.consent, now.stage) == ("declined", "opted_out")
        outcome = draft_for_lead(db, now, cfg, None)
        assert outcome.message is None and "opted out" in outcome.reason
    assert message_of(db, pending).status == "skipped"
    untouched = fresh(db, other)
    assert (untouched.consent, untouched.stage) == ("unknown", "published")
    assert draft_for_lead(db, untouched, cfg, None).message is not None


def test_opt_out_keeps_the_record_of_what_was_sent(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run
) -> None:
    sent = queue()
    assert run(cfg).sent == [sent.id]
    assert sent.to_address is not None
    record_opt_out(db, sent.to_address, "asked by phone")
    assert message_of(db, sent).status == "sent"
    assert db.suppression_reason(sent.to_address) == "asked by phone"


def test_domain_opt_out_covers_every_address_of_the_domain(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    one = make_lead("1", contacts=(generic("info@group.example"),))
    two = make_lead("2", contacts=(generic("sales@group.example"),))
    other = make_lead("3", contacts=(generic("info@notgroup.example"),))
    assert record_opt_out(db, "@group.example") == sorted([one.lead_id, two.lead_id])
    assert fresh(db, other).stage == "published"


def test_opted_in_property_gets_one_email_after_the_hand_sent_first_touch(
    db: Registry,
    cfg: AppConfig,
    make_lead: Lead,
    approve: Callable[[OutreachMessage], None],
    run: Run,
    mailer: Any,
) -> None:
    lead = make_lead(country="SA")
    first = draft_for_lead(db, lead, cfg, None).message
    assert first is not None and first.channel == "contact_form" and first.id is not None
    db.update_message(first.id, status="sent", sent_at=OPEN - timedelta(days=3))
    db.set_stage(lead.lead_id, "contacted")
    assert draft_for_lead(db, fresh(db, lead), cfg, None).message is None

    db.set_consent(lead.lead_id, "granted")
    email = draft_for_lead(db, fresh(db, lead), cfg, None).message
    assert email is not None and email.channel == "email"
    assert email.compliance is not None and email.compliance.can_email
    again = draft_for_lead(db, fresh(db, lead), cfg, None)
    assert again.message is None and "already exists" in again.reason

    approve(email)
    report = run(cfg, datetime(2026, 3, 9, 8, 0, tzinfo=UTC))  # Monday 11:00 in Riyadh
    assert report.skipped == {} and report.sent == [email.id]
    assert [m.to for m in mailer.sent] == [email.to_address]
    after = draft_for_lead(db, fresh(db, lead), cfg, None)
    assert after.message is None
    assert len(db.list_messages(lead_id=lead.lead_id, channel="email")) == 1


def test_opted_in_property_with_a_skipped_first_touch_also_gets_its_email(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    lead = make_lead(country="SA", source="booking")
    first = draft_for_lead(db, lead, cfg, None).message
    assert first is not None and first.channel == "ota_chat" and first.id is not None
    db.update_message(first.id, status="skipped")
    db.set_consent(lead.lead_id, "granted")
    email = draft_for_lead(db, fresh(db, lead), cfg, None).message
    assert email is not None and email.channel == "email"


def test_opt_in_replaces_a_first_touch_that_was_still_waiting(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    lead = make_lead(country="SA")
    waiting = draft_for_lead(db, lead, cfg, None).message
    db.set_consent(lead.lead_id, "granted")
    email = draft_for_lead(db, fresh(db, lead), cfg, None).message
    assert email is not None and email.channel == "email"
    assert message_of(db, waiting).status == "skipped"


def test_opted_in_property_without_an_address_gets_no_second_hand_sent_message(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    lead = make_lead(country="SA", contacts=())
    first = draft_for_lead(db, lead, cfg, None).message
    assert first is not None and first.id is not None
    db.update_message(first.id, status="sent", sent_at=OPEN)
    db.set_consent(lead.lead_id, "granted")
    outcome = draft_for_lead(db, fresh(db, lead), cfg, None)
    assert outcome.message is None and "no address can be emailed" in outcome.reason


def test_declined_consent_never_drafts_or_sends(
    db: Registry, cfg: AppConfig, make_lead: Lead, queue: Callable[..., OutreachMessage], run: Run
) -> None:
    refused = make_lead("1")
    db.set_consent(refused.lead_id, "declined")
    assert draft_for_lead(db, fresh(db, refused), cfg, None).message is None

    approved = queue("2")
    db.set_consent(approved.lead_id, "declined")
    report = run(cfg)
    assert report.sent == [] and "opted out" in report.skipped[approved.id or 0]
    assert message_of(db, approved).status == "skipped"


# ---------------------------------------------------------------- sending


def test_approved_email_is_sent_and_recorded(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue()
    report = run(cfg)

    assert report == SendReport(sent=[message.id or 0])
    email = mailer.sent[0]
    assert (email.to, email.subject) == (message.to_address, message.subject)
    assert (email.text, email.html) == (message.body_text, message.body_html)
    assert email.reply_to == "hello@lumenstay.example"
    assert email.headers == {"List-Unsubscribe": UNSUBSCRIBE}
    stored = message_of(db, message)
    assert (stored.status, stored.sent_at, stored.provider_id) == ("sent", OPEN, "id-1")
    lead = db.get_lead(message.lead_id)
    assert lead is not None and lead.stage == "contacted"
    events = [kind for kind, _data, _at in db.events_for(message.lead_id)]
    assert events.count("email_sent") == 1
    assert run.checked == [message.preview_url]
    assert run(cfg).sent == [] and len(mailer.sent) == 1


def test_drafts_are_sent_only_when_approval_is_switched_off(
    db: Registry, make_cfg: Cfg, make_lead: Lead, run: Run, mailer: Any
) -> None:
    cfg = make_cfg()
    draft = draft_for_lead(db, make_lead(), cfg, None).message
    assert draft is not None
    assert run(cfg) == SendReport()
    assert mailer.sent == []
    assert run(make_cfg(outreach={"require_approval": False})).sent == [draft.id]


def test_hand_sent_channels_are_never_emailed(
    db: Registry,
    cfg: AppConfig,
    make_lead: Lead,
    approve: Callable[[OutreachMessage], None],
    run: Run,
    mailer: Any,
) -> None:
    chat = draft_for_lead(db, make_lead(country="SA"), cfg, None).message
    assert chat is not None and chat.channel == "contact_form"
    approve(chat)
    assert run(cfg, datetime(2026, 3, 8, 8, 0, tzinfo=UTC)) == SendReport()
    assert mailer.sent == [] and message_of(db, chat).status == "approved"


def test_incomplete_sender_identity_stops_the_run(
    make_cfg: Cfg, queue: Callable[..., OutreachMessage], run: Run, mailer: Any, db: Registry
) -> None:
    message = queue()
    report = run(make_cfg(sender={"company_name": ""}))
    assert report.sent == [] and report.stopped_reason is not None
    assert "sender.company_name" in report.stopped_reason
    assert mailer.sent == [] and message_of(db, message).status == "approved"


def test_suppressed_address_is_skipped_for_good(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue()
    db.suppress(message.to_address or "", "complained")
    report = run(cfg)
    assert mailer.sent == []
    assert "suppression list (complained)" in report.skipped[message.id or 0]
    stored = message_of(db, message)
    assert stored.status == "skipped" and stored.error and "suppression" in stored.error
    lead = db.get_lead(message.lead_id)
    assert lead is not None and lead.stage == "published"


def test_suppressed_domain_is_skipped(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue(contacts=(generic("info@group.example"),))
    db.suppress("@group.example", "whole group opted out")
    assert "whole group opted out" in run(cfg).skipped[message.id or 0]
    assert mailer.sent == []


def test_address_already_reached_through_another_property_is_skipped(
    db: Registry,
    cfg: AppConfig,
    make_lead: Lead,
    queue: Callable[..., OutreachMessage],
    run: Run,
    mailer: Any,
) -> None:
    first = queue("1", contacts=(generic("bookings@manager.example"),))
    second = queue("2")
    assert second.id is not None
    db.update_message(second.id, to_address="Bookings@Manager.example")

    report = run(cfg)
    assert report.sent == [first.id]
    assert "already contacted" in report.skipped[second.id]
    assert message_of(db, second).status == "skipped"
    assert len(mailer.sent) == 1


def test_property_already_contacted_is_skipped(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue()
    extra = message.model_copy(update={"id": None, "to_address": "other@villa.example"})
    extra_id = db.add_message(extra)
    db.update_message(extra_id, status="approved")
    report = run(cfg)
    assert report.sent == [message.id]
    assert "already contacted" in report.skipped[extra_id]
    assert len(mailer.sent) == 1


def test_compliance_is_checked_again_at_send_time(
    db: Registry, make_cfg: Cfg, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue()
    report = run(make_cfg(outreach={"market_overrides": {"US": "consent"}}))
    assert mailer.sent == []
    assert "compliance no longer allows it" in report.skipped[message.id or 0]
    assert "market_overrides" in report.skipped[message.id or 0]
    assert message_of(db, message).status == "skipped"


def test_a_body_that_lost_its_footer_is_held_back(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue()
    assert message.id is not None
    db.update_message(message.id, body_text="Hello, have a look at our film.")
    report = run(cfg)
    assert mailer.sent == []
    assert "postal address" in report.skipped[message.id]
    assert message_of(db, message).status == "approved"


def test_unreachable_preview_holds_the_message_for_a_later_run(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue()
    run.unreachable.add(message.preview_url or "")
    report = run(cfg)
    assert mailer.sent == []
    assert "does not answer" in report.skipped[message.id or 0]
    assert message_of(db, message).status == "approved"
    run.unreachable.clear()
    assert run(cfg).sent == [message.id]


def test_per_domain_cap_holds_the_second_message_but_not_other_domains(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    first = queue("1", contacts=(generic("info@group.example"),))
    second = queue("2", contacts=(generic("sales@group.example"),))
    third = queue("3")
    report = run(cfg)
    assert report.sent == [first.id, third.id]
    assert "per-domain limit" in report.skipped[second.id or 0]
    assert message_of(db, second).status == "approved"
    assert report.stopped_reason is None
    assert run(cfg, OPEN + timedelta(hours=24, minutes=1)).sent == [second.id]


def test_daily_cap_counts_a_rolling_24_hours_and_stops_the_run(
    db: Registry, make_cfg: Cfg, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    cfg = make_cfg(outreach={"daily_limit": 2})
    messages = [queue(str(n)) for n in range(1, 5)]

    report = run(cfg)
    assert report.sent == [messages[0].id, messages[1].id]
    assert report.stopped_reason is not None and "daily limit reached: 2" in report.stopped_reason
    assert report.skipped == {}
    assert [message_of(db, m).status for m in messages[2:]] == ["approved", "approved"]

    almost = run(cfg, OPEN + timedelta(hours=23, minutes=59))
    assert almost.sent == [] and almost.stopped_reason is not None
    wednesday = run(cfg, OPEN + timedelta(hours=24, minutes=1))
    assert wednesday.sent == [messages[2].id, messages[3].id]
    assert len(mailer.sent) == 4


def test_daily_limit_zero_sends_nothing(
    make_cfg: Cfg, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    queue()
    report = run(make_cfg(outreach={"daily_limit": 0}))
    assert report.sent == [] and mailer.sent == []
    assert report.stopped_reason is not None and "daily limit" in report.stopped_reason


def test_run_limit_stops_after_that_many_emails(
    cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run
) -> None:
    messages = [queue(str(n)) for n in range(1, 4)]
    report = run(cfg, limit=1)
    assert report.sent == [messages[0].id]
    assert report.stopped_reason == "run limit reached: 1 emails"


def test_a_random_delay_within_the_configured_range_separates_sends(
    cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run
) -> None:
    for n in range(1, 5):
        queue(str(n))
    assert len(run(cfg).sent) == 4
    assert len(run.sleeps) == 3
    assert all(45 <= delay <= 120 for delay in run.sleeps)
    assert len(set(run.sleeps)) > 1


@pytest.mark.parametrize(
    ("at", "is_open"),
    [
        (datetime(2026, 3, 10, 12, 59, tzinfo=UTC), False),  # 08:59 in New York
        (datetime(2026, 3, 10, 13, 0, tzinfo=UTC), True),  # 09:00
        (datetime(2026, 3, 10, 20, 59, tzinfo=UTC), True),  # 16:59
        (datetime(2026, 3, 10, 21, 0, tzinfo=UTC), False),  # 17:00
        (datetime(2026, 3, 14, 15, 0, tzinfo=UTC), False),  # Saturday 11:00
    ],
)
def test_send_window_boundaries_in_the_recipient_time_zone(
    cfg: AppConfig, at: datetime, is_open: bool
) -> None:
    assert (window_closed_reason(market_for("US"), cfg.outreach, at) is None) is is_open


def test_closed_window_stops_cleanly_and_keeps_the_message_queued(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue()
    report = run(cfg, datetime(2026, 3, 10, 3, 0, tzinfo=UTC))
    assert report.sent == [] and mailer.sent == []
    assert "outside the send window 09:00-17:00" in report.skipped[message.id or 0]
    assert "America/New_York" in report.skipped[message.id or 0]
    assert report.stopped_reason is not None and "send window closed" in report.stopped_reason
    assert message_of(db, message).status == "approved"
    assert run.checked == []


def test_weekend_is_judged_in_the_recipient_time_zone(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    message = queue(country="AU")
    # Friday 23:30 UTC is already Saturday 10:30 in Sydney.
    friday = run(cfg, datetime(2026, 3, 13, 23, 30, tzinfo=UTC))
    assert friday.sent == []
    assert "it is Saturday 10:30 in Australia/Sydney" in friday.skipped[message.id or 0]
    assert friday.stopped_reason is not None
    # Sunday 23:30 UTC is Monday 10:30 in Sydney.
    assert run(cfg, datetime(2026, 3, 15, 23, 30, tzinfo=UTC)).sent == [message.id]


def test_friday_is_a_weekend_day_in_the_gulf(cfg: AppConfig) -> None:
    friday = datetime(2026, 3, 13, 8, 0, tzinfo=UTC)  # 11:00 in Doha and Dubai
    thursday = friday - timedelta(days=1)
    qatar, emirates = market_for("QA"), market_for("AE")
    assert "Friday 11:00 in Asia/Qatar" in (window_closed_reason(qatar, cfg.outreach, friday) or "")
    assert window_closed_reason(qatar, cfg.outreach, thursday) is None
    assert window_closed_reason(emirates, cfg.outreach, friday) is None


def test_unknown_market_uses_utc_and_the_configured_days(make_cfg: Cfg) -> None:
    out = make_cfg(
        outreach={"send_window_start": 8, "send_window_end": 12, "send_weekdays": [5]}
    ).outreach
    saturday = datetime(2026, 3, 14, 8, 0, tzinfo=UTC)
    assert window_closed_reason(None, out, saturday) is None
    assert window_closed_reason(None, out, saturday.replace(hour=12)) is not None
    assert window_closed_reason(None, out, saturday - timedelta(days=1)) is not None


def test_one_closed_window_does_not_hold_back_another_market(
    cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run
) -> None:
    sydney = queue("1", country="AU")
    new_york = queue("2")
    report = run(cfg)  # Tuesday 15:00 UTC: 02:00 in Sydney, 11:00 in New York
    assert report.sent == [new_york.id]
    assert sydney.id in report.skipped
    assert report.stopped_reason is not None and "1 message(s)" in report.stopped_reason


def test_permanent_failure_marks_failed_suppresses_the_address_and_continues(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    bounced = queue(
        "1", contacts=(generic("gone@villa.example", 90), generic("info@villa.example", 50))
    )
    fine = queue("2")
    mailer.errors.append(MailerError("gone@villa.example permanently bounced", permanent=True))

    report = run(cfg)

    assert report.sent == [fine.id] and report.failed == [bounced.id]
    assert "permanently bounced" in report.skipped[bounced.id or 0]
    assert report.stopped_reason is None
    stored = message_of(db, bounced)
    assert stored.status == "failed" and stored.error == "gone@villa.example permanently bounced"
    assert db.suppression_reason("gone@villa.example") == "bounced"

    lead = db.get_lead(bounced.lead_id)
    assert lead is not None and lead.stage == "published"
    retry = draft_for_lead(db, lead, cfg, None).message
    assert retry is not None and retry.to_address == "info@villa.example"


def test_transient_failure_keeps_the_message_approved_and_stops_the_run(
    db: Registry, cfg: AppConfig, queue: Callable[..., OutreachMessage], run: Run, mailer: Any
) -> None:
    first, second = queue("1"), queue("2")
    mailer.errors.append(MailerError("Resend responded HTTP 503: unavailable", permanent=False))

    report = run(cfg)

    assert report.sent == [] and report.failed == [] and mailer.sent == []
    assert report.stopped_reason is not None and "HTTP 503" in report.stopped_reason
    assert [message_of(db, m).status for m in (first, second)] == ["approved", "approved"]
    assert db.suppression_reason(first.to_address or "") is None
    assert run(cfg).sent == [first.id, second.id]
