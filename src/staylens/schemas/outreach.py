"""Outreach contracts: markets, compliance decisions and messages."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol

from pydantic import Field

from staylens.schemas.common import Model, utcnow

ComplianceLevel = Literal["standard", "caution", "consent"]
ConsentState = Literal["unknown", "granted", "declined"]
Channel = Literal["email", "ota_chat", "contact_form"]
MessageStatus = Literal["draft", "approved", "sent", "failed", "skipped"]


class Market(Model):
    """Cold B2B email rules of one country. Working guidance for a seller, not legal advice.

    ``standard``: allowed with honest headers and an opt-out.
    ``caution``: fine for companies and generic company addresses, not for named individuals
    or sole traders.
    ``consent``: prior consent is usually required even B2B, so the first touch goes through
    another channel.
    """

    code: str
    name: str
    region: str
    time_zone: str
    compliance: ComplianceLevel
    compliance_note: str
    tlds: list[str] = Field(default_factory=list)


class ComplianceDecision(Model):
    market_code: str
    level: ComplianceLevel
    note: str
    can_email: bool
    reason: str


class OutgoingEmail(Model):
    to: str
    subject: str
    text: str
    html: str | None = None
    reply_to: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)


class SendResult(Model):
    provider: str
    provider_id: str | None = None
    detail: str = ""


class Mailer(Protocol):
    """Port every mail provider implements. Raises MailerError when a send fails."""

    name: str

    def send(self, email: OutgoingEmail) -> SendResult: ...


class OutreachMessage(Model):
    id: int | None = None
    lead_id: str
    channel: Channel
    to_address: str | None = Field(default=None, description="Email address; None for ota_chat")
    subject: str | None = None
    body_text: str
    body_html: str | None = None
    status: MessageStatus = "draft"
    compliance: ComplianceDecision | None = None
    preview_url: str | None = None
    provider_id: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    approved_at: datetime | None = None
    sent_at: datetime | None = None
