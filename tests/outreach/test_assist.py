from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from staylens.config import AppConfig
from staylens.outreach.assist import (
    assist_session,
    instructions,
    parse_answer,
    plan_step,
    record_answer,
)
from staylens.outreach.send import draft_for_lead
from staylens.schemas.leads import LeadRecord
from staylens.schemas.outreach import OutreachMessage
from staylens.storage.db import Registry
from staylens.storage.workspace import Workspace

Lead = Callable[..., LeadRecord]
WHEN = datetime(2026, 3, 10, 9, 0, tzinfo=UTC)


def chat_for(db: Registry, cfg: AppConfig, lead: LeadRecord) -> OutreachMessage:
    message = draft_for_lead(db, lead, cfg, None).message
    assert message is not None and message.channel != "email"
    return message


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("sent", "sent"),
        (" SENT \n", "sent"),
        ("s", "sent"),
        ("done", "sent"),
        ("skip", "skip"),
        ("quit", "quit"),
        ("q", "quit"),
        ("", None),
        ("yes", None),
        ("y", None),
        ("sent?", None),
        ("not sent", None),
    ],
)
def test_only_a_clear_answer_is_accepted(text: str, answer: str | None) -> None:
    assert parse_answer(text) == answer


def test_listing_inbox_message_opens_the_listing_and_form_message_the_website(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    ota = make_lead("1", country="SA", source="airbnb")
    site = make_lead("2", country="SA", website="villa-amara.example/contact")

    inbox = plan_step(chat_for(db, cfg, ota), ota, already_contacted=False)
    assert (inbox.action, inbox.url) == ("open", "https://listing.example/airbnb/1")
    assert "Airbnb" in inbox.reason

    form = plan_step(chat_for(db, cfg, site), site, already_contacted=False)
    assert (form.action, form.url) == ("open", "https://villa-amara.example/contact")


def test_nothing_is_opened_for_properties_that_must_not_be_contacted(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    lead = make_lead(country="SA")
    message = chat_for(db, cfg, lead)

    contacted = plan_step(message, lead, already_contacted=True)
    assert (contacted.action, contacted.url) == ("skip", None)
    assert "already contacted" in contacted.reason

    declined = lead.model_copy(update={"consent": "declined"})
    assert plan_step(message, declined, already_contacted=False).reason == "the property opted out"
    opted_out = lead.model_copy(update={"stage": "opted_out"})
    assert plan_step(message, opted_out, already_contacted=False).action == "skip"
    assert plan_step(message, None, already_contacted=False).action == "skip"


def test_messages_without_a_usable_web_address_or_of_another_channel_are_skipped(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    lead = make_lead("1", country="SA")
    message = chat_for(db, cfg, lead)
    for website in (None, "", "javascript:alert(1)", "ftp://villa.example"):
        listing = lead.listing.model_copy(update={"website": website})
        step = plan_step(
            message, lead.model_copy(update={"listing": listing}), already_contacted=False
        )
        assert step.action == "skip" and "no web address" in step.reason, website

    email_lead = make_lead("2")
    email = draft_for_lead(db, email_lead, cfg, None).message
    assert email is not None and email.channel == "email"
    assert plan_step(email, email_lead, already_contacted=False).action == "skip"


def test_instructions_leave_the_sending_to_the_operator(
    db: Registry, cfg: AppConfig, make_lead: Lead
) -> None:
    lead = make_lead(country="SA", source="booking")
    message = chat_for(db, cfg, lead)
    step = plan_step(message, lead, already_contacted=False)

    copied = instructions(message, lead, step, copied=True, open_error=None)
    assert f"Message #{message.id} for Villa Amara" in copied
    assert f"Opened {step.url}" in copied
    assert "on the clipboard" in copied and "press send yourself" in copied
    assert message.body_text not in copied
    assert copied.endswith("[sent / skip / quit]")

    by_hand = instructions(message, lead, step, copied=False, open_error="HTTP 403")
    assert "Could not open" in by_hand and "HTTP 403" in by_hand
    assert message.body_text in by_hand and "press send yourself" in by_hand


def test_sent_answer_records_the_contact(db: Registry, cfg: AppConfig, make_lead: Lead) -> None:
    lead = make_lead(country="SA", source="agoda")
    message = chat_for(db, cfg, lead)
    assert message.id is not None

    record_answer(db, message, "sent", WHEN)

    stored = db.get_message(message.id)
    assert stored is not None and (stored.status, stored.sent_at) == ("sent", WHEN)
    after = db.get_lead(lead.lead_id)
    assert after is not None and after.stage == "contacted"
    events = db.events_for(lead.lead_id)
    assert [data for kind, data, _at in events if kind == "assisted_sent"] == [
        {"id": message.id, "channel": "ota_chat"}
    ]
    assert db.was_contacted(lead.lead_id)


def test_skip_and_quit_answers(db: Registry, cfg: AppConfig, make_lead: Lead) -> None:
    skipped_lead, quit_lead = make_lead("1", country="SA"), make_lead("2", country="SA")
    skipped, left = chat_for(db, cfg, skipped_lead), chat_for(db, cfg, quit_lead)
    assert skipped.id is not None and left.id is not None

    record_answer(db, skipped, "skip", WHEN)
    record_answer(db, left, "quit", WHEN)

    stored = db.get_message(skipped.id)
    assert stored is not None and stored.status == "skipped" and stored.sent_at is None
    assert stored.error == "skipped by the operator"
    untouched = db.get_message(left.id)
    assert untouched is not None and untouched.status == "draft"
    for lead in (skipped_lead, quit_lead):
        after = db.get_lead(lead.lead_id)
        assert after is not None and after.stage == "drafted"


def test_session_without_anything_to_open_never_starts_a_browser_or_asks(
    db: Registry,
    cfg: AppConfig,
    make_lead: Lead,
    approve: Callable[[OutreachMessage], None],
    tmp_path: Path,
) -> None:
    waiting = chat_for(db, cfg, make_lead("1", country="SA"))
    opted_out_lead = make_lead("2", country="SA")
    opted_out = chat_for(db, cfg, opted_out_lead)
    approve(opted_out)
    db.set_consent(opted_out_lead.lead_id, "declined")
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return "sent"

    handled = assist_session(db, cfg, Workspace(tmp_path / "ws"), ask=ask)

    assert handled == 1 and asked == []
    assert not (tmp_path / "ws" / "browser-profile").exists()
    assert waiting.id is not None and opted_out.id is not None
    unapproved = db.get_message(waiting.id)
    assert unapproved is not None and unapproved.status == "draft"
    dropped = db.get_message(opted_out.id)
    assert dropped is not None and (dropped.status, dropped.error) == (
        "skipped",
        "the property opted out",
    )
