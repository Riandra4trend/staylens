"""Assisted sending for channels the tool must not automate: listing-platform inboxes and
website contact forms.

The tool's part ends at the operator's hands. It opens the right page in a visible browser
with a persistent profile (so a sign-in done once by the operator survives), puts the reviewed
message on the clipboard, and asks what happened. The operator signs in, finds the message
box, pastes, reads and presses send. Nothing here types into, fills or submits a third-party
form, clicks through one, or reads or stores credentials; the only script run in the page is
the clipboard write (and a read-back of our own text to confirm it).

What to do with each message is decided by pure functions (``plan_step``, ``parse_answer``,
``record_answer``) so the rules are testable without a browser: a property that opted out or
was already contacted is skipped without opening anything, and an answer that is not one of
sent / skip / quit is asked again instead of being guessed.

When the clipboard is unavailable (an http page, a blocked or failed navigation) the message
text is shown in the prompt instead, so the operator can still copy it by hand.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from staylens.config import AppConfig
from staylens.errors import FetchError
from staylens.fetch.browser import BrowserSession
from staylens.outreach.compose import SOURCE_LABELS
from staylens.schemas.common import utcnow
from staylens.schemas.leads import LeadRecord
from staylens.schemas.outreach import OutreachMessage
from staylens.storage.db import Registry
from staylens.storage.workspace import Workspace

if TYPE_CHECKING:
    from playwright.sync_api import Page

log = logging.getLogger(__name__)

AssistAnswer = Literal["sent", "skip", "quit"]
ASSIST_CHANNELS = frozenset({"ota_chat", "contact_form"})
_ANSWERS: dict[str, AssistAnswer] = {
    "sent": "sent",
    "s": "sent",
    "done": "sent",
    "skip": "skip",
    "k": "skip",
    "quit": "quit",
    "q": "quit",
    "exit": "quit",
}
_COPY_SCRIPT = "text => navigator.clipboard.writeText(text)"
_READ_SCRIPT = "() => navigator.clipboard.readText()"


@dataclass(frozen=True)
class AssistStep:
    """``open``: show ``url`` to the operator. ``skip``: record the message as skipped."""

    action: Literal["open", "skip"]
    url: str | None
    reason: str


def parse_answer(text: str) -> AssistAnswer | None:
    """The operator's answer, or None when it is not clearly one of sent / skip / quit."""
    return _ANSWERS.get(text.strip().lower())


def _http_url(raw: str | None) -> str | None:
    """An http(s) address to open, or None. A bare host gets https; any other scheme
    (javascript:, mailto:, ftp:) is never handed to the browser."""
    text = (raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:(?!\d)", text):
            return None
        text = f"https://{text}"
    parts = urlsplit(text)
    usable = parts.scheme in ("http", "https") and parts.hostname and "." in parts.hostname
    return text if usable else None


def plan_step(
    message: OutreachMessage, lead: LeadRecord | None, *, already_contacted: bool
) -> AssistStep:
    """What to do with one approved listing-inbox or contact-form message."""
    if message.channel not in ASSIST_CHANNELS:
        return AssistStep("skip", None, f"{message.channel} messages are not sent by hand")
    if lead is None:
        return AssistStep("skip", None, "the property is no longer in the registry")
    if lead.consent == "declined" or lead.stage == "opted_out":
        return AssistStep("skip", None, "the property opted out")
    if already_contacted:
        return AssistStep("skip", None, "the property was already contacted")
    if message.channel == "ota_chat":
        url = _http_url(lead.listing.url)
        where = f"the listing on {SOURCE_LABELS.get(lead.listing.source, 'the platform')}"
    else:
        url = _http_url(lead.listing.website)
        where = "the property's website"
    if url is None:
        return AssistStep("skip", None, f"there is no web address for {where}")
    return AssistStep("open", url, where)


def instructions(
    message: OutreachMessage,
    lead: LeadRecord,
    step: AssistStep,
    *,
    copied: bool,
    open_error: str | None,
) -> str:
    """What the operator is told before answering sent / skip / quit."""
    lines = [f"Message #{message.id} for {lead.listing.name}: {step.reason}"]
    if open_error is None:
        lines.append(f"Opened {step.url}")
    else:
        lines.append(f"Could not open {step.url} ({open_error}); open it in the window yourself.")
    target = (
        "the message box to the host (sign in yourself if asked)"
        if message.channel == "ota_chat"
        else "the contact form"
    )
    if copied:
        lines.append(f"The message is on the clipboard. Find {target}, paste it, read it and")
        lines.append("press send yourself.")
    else:
        lines.append("The clipboard is not available on this page. Copy the text below into")
        lines.append(f"{target}, read it and press send yourself:")
        lines.extend(["", message.body_text, ""])
    lines.append("What happened? [sent / skip / quit]")
    return "\n".join(lines)


def record_answer(
    db: Registry, message: OutreachMessage, answer: AssistAnswer, now: datetime
) -> None:
    """Store the operator's answer. ``quit`` changes nothing: the message stays approved."""
    if message.id is None:
        raise ValueError("the message has not been stored yet")
    if answer == "sent":
        db.update_message(message.id, status="sent", sent_at=now.astimezone(UTC), error=None)
        db.add_event(
            message.lead_id, "assisted_sent", {"id": message.id, "channel": message.channel}
        )
        db.set_stage(message.lead_id, "contacted")
    elif answer == "skip":
        _skip(db, message, "skipped by the operator")


def _skip(db: Registry, message: OutreachMessage, reason: str) -> None:
    assert message.id is not None
    db.update_message(message.id, status="skipped", error=reason)
    db.add_event(message.lead_id, "message_skipped", {"id": message.id, "reason": reason})


def _copy_to_clipboard(page: Page, text: str) -> bool:
    """Place ``text`` on the system clipboard through the page; False when the page cannot
    (no secure context, no focus, permission refused)."""
    from playwright.sync_api import Error

    try:
        page.bring_to_front()
        page.evaluate(_COPY_SCRIPT, text)
        # Windows hands text back with CRLF line ends.
        return str(page.evaluate(_READ_SCRIPT)).replace("\r\n", "\n") == text
    except Error as exc:
        log.debug("clipboard unavailable: %s", str(exc).splitlines()[0])
        return False


def assist_session(
    db: Registry,
    cfg: AppConfig,
    workspace: Workspace,
    *,
    ask: Callable[[str], str],
    now: Callable[[], datetime] = utcnow,
) -> int:
    """Walk the operator through every approved listing-inbox and contact-form message.
    Returns how many messages were recorded as sent or skipped."""
    handled = 0
    to_open: list[tuple[OutreachMessage, LeadRecord, AssistStep]] = []
    for message in db.list_messages(status="approved"):
        if message.channel not in ASSIST_CHANNELS:
            continue
        lead = db.get_lead(message.lead_id)
        step = plan_step(message, lead, already_contacted=db.was_contacted(message.lead_id))
        if step.action == "skip" or lead is None:
            _skip(db, message, step.reason)
            handled += 1
        else:
            to_open.append((message, lead, step))
    if not to_open:
        return handled

    configured = cfg.fetch.browser.profile_dir
    profile_dir = Path(configured).expanduser() if configured else workspace.browser_profile_dir
    with BrowserSession(cfg, profile_dir=profile_dir, headless=False) as session:
        session.context.grant_permissions(["clipboard-read", "clipboard-write"])
        page = session.new_page()
        for message, lead, step in to_open:
            assert step.url is not None
            open_error: str | None = None
            try:
                session.goto(page, step.url)
            except FetchError as exc:
                open_error = str(exc)
            copied = _copy_to_clipboard(page, message.body_text)
            prompt = instructions(message, lead, step, copied=copied, open_error=open_error)
            answer = parse_answer(ask(prompt))
            while answer is None:
                answer = parse_answer(ask("Please answer sent, skip or quit"))
            if answer == "quit":
                break
            record_answer(db, message, answer, now())
            handled += 1
    return handled
