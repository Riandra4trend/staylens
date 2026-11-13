"""Shared builders for the outreach tests: a configured sender, a registry on disk, leads
with a published preview, and a reasoning backend that answers from a script."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from staylens.config import AppConfig
from staylens.reasoning.base import BackendResponse, ReasoningBackend, ReasoningRequest
from staylens.reasoning.engine import ReasoningEngine
from staylens.schemas.leads import Contact, LeadRecord, Listing, PreviewRecord
from staylens.schemas.outreach import OutgoingEmail, OutreachMessage, SendResult
from staylens.storage.db import Registry

POSTAL = "Jl. Raya Seminyak 21, Kuta, Bali 80361, Indonesia"
PREVIEW_URL = "https://view.lumenstay.example/q3Zk9vTt1xYb/"

ConfigFactory = Callable[..., AppConfig]
LeadFactory = Callable[..., LeadRecord]


@pytest.fixture
def make_cfg() -> ConfigFactory:
    def build(**sections: dict[str, Any]) -> AppConfig:
        data: dict[str, Any] = {
            "sender": {
                "company_name": "Lumen Stay Studio",
                "sender_name": "Rian Dewanto",
                "email_from": "rian@lumenstay.example",
                "reply_to": "hello@lumenstay.example",
                "postal_address": POSTAL,
                "website": "https://lumenstay.example",
            },
            "outreach": {"min_delay_s": 45, "max_delay_s": 120},
        }
        for name, values in sections.items():
            data[name] = {**data.get(name, {}), **values}
        return AppConfig.model_validate(data)

    return build


@pytest.fixture
def cfg(make_cfg: ConfigFactory) -> AppConfig:
    return make_cfg()


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Registry]:
    registry = Registry(tmp_path / "staylens.db")
    yield registry
    registry.close()


@pytest.fixture
def make_lead(db: Registry) -> LeadFactory:
    """Store a lead with contacts and (by default) a published, unexpired preview."""

    def build(
        source_id: str = "1",
        *,
        source: str = "google_maps",
        name: str = "Villa Amara",
        country: str | None = "US",
        website: str | None = "https://villa-amara.example",
        contacts: tuple[Contact, ...] | None = None,
        preview: str = "published",
        stage: str = "published",
        **listing: Any,
    ) -> LeadRecord:
        item = Listing(
            source=source,
            source_id=source_id,
            url=f"https://listing.example/{source}/{source_id}",
            name=name,
            country_code=country,
            website=website,
            **listing,
        )
        db.upsert_listing(item)
        if contacts is None:
            contacts = (Contact(email=f"info@stay{source_id}.example", kind="generic", score=80),)
        db.replace_contacts(item.lead_id, list(contacts))
        now = datetime.now(UTC)
        if preview != "none":
            db.put_preview(
                PreviewRecord(
                    lead_id=item.lead_id,
                    token=f"tok{source_id}{source}",
                    url=PREVIEW_URL,
                    published_at=None if preview == "unpublished" else now - timedelta(days=1),
                    expires_at=now + timedelta(days=-1 if preview == "expired" else 20),
                )
            )
        db.set_stage(item.lead_id, stage)  # type: ignore[arg-type]
        lead = db.get_lead(item.lead_id)
        assert lead is not None
        return lead

    return build


class ScriptedBackend(ReasoningBackend):
    """Answers each request with the next scripted object (the last one repeats)."""

    name = "scripted"

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.requests: list[ReasoningRequest] = []

    def available(self) -> tuple[bool, str]:
        return True, "scripted"

    def default_model(self) -> str | None:
        return "scripted-1"

    def complete(self, request: ReasoningRequest, workdir: Path) -> BackendResponse:
        self.requests.append(request)
        data = self.answers[min(len(self.requests), len(self.answers)) - 1]
        return BackendResponse(data=data, text=json.dumps(data))


@pytest.fixture
def scripted_engine(
    cfg: AppConfig, db: Registry, tmp_path: Path
) -> Callable[..., tuple[ReasoningEngine, ScriptedBackend]]:
    def build(*answers: dict[str, Any]) -> tuple[ReasoningEngine, ScriptedBackend]:
        backend = ScriptedBackend(*answers)
        engine = ReasoningEngine(
            cfg.reasoning, db, tmp_path / "reasoning", backend=backend, sleep=lambda _s: None
        )
        return engine, backend

    return build


class RecordingMailer:
    """Mailer double: records what it was asked to send, or raises the queued errors."""

    name = "recording"

    def __init__(self) -> None:
        self.sent: list[OutgoingEmail] = []
        self.errors: list[Exception] = []

    def send(self, email: OutgoingEmail) -> SendResult:
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append(email)
        return SendResult(provider=self.name, provider_id=f"id-{len(self.sent)}")


@pytest.fixture
def mailer() -> RecordingMailer:
    return RecordingMailer()


@pytest.fixture
def approve(db: Registry) -> Callable[[OutreachMessage], None]:
    def run(message: OutreachMessage) -> None:
        assert message.id is not None
        db.update_message(message.id, status="approved", approved_at=datetime.now(UTC))

    return run
