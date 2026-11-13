"""Registry behaviour the pipeline relies on: merging reads, outreach history, suppressions."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from staylens.schemas.common import utcnow
from staylens.schemas.leads import Contact, LeadScore, Listing, Photo
from staylens.schemas.outreach import OutreachMessage
from staylens.schemas.tour import TourConfig, TourScene
from staylens.storage.db import Registry, merge_listings


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Registry]:
    registry = Registry(tmp_path / "t.db")
    yield registry
    registry.close()


def listing(source_id: str = "1", **fields: object) -> Listing:
    base: dict[str, object] = {
        "source": "agoda",
        "source_id": source_id,
        "url": f"https://www.agoda.com/p/{source_id}",
        "name": f"Villa {source_id}",
    }
    return Listing.model_validate({**base, **fields})


def photos(count: int) -> list[Photo]:
    return [Photo(url=f"https://img.test/{n}.jpg") for n in range(count)]


def test_summary_read_after_detail_read_keeps_the_detail() -> None:
    detail = listing(photos=photos(12), description="Three bedrooms", detail_fetched=True)
    summary = listing(photos=photos(3), price_per_night=420.0, currency="USD")
    merged = merge_listings(detail, summary)
    assert len(merged.photos) == 12
    assert merged.description == "Three bedrooms"
    assert merged.detail_fetched is True
    assert merged.price_per_night == 420.0


def test_upsert_reports_new_only_once_and_merges(db: Registry) -> None:
    assert db.upsert_listing(listing(photos=photos(9), detail_fetched=True)) is True
    assert db.upsert_listing(listing(star_rating=5)) is False
    lead = db.get_lead("agoda:1")
    assert lead is not None
    assert len(lead.listing.photos) == 9 and lead.listing.star_rating == 5


def test_tier_filter_returns_that_tier_or_better_best_first(db: Registry) -> None:
    for source_id, score, tier in (("1", 80.0, "A"), ("2", 62.0, "B"), ("3", 50.0, "C")):
        db.upsert_listing(listing(source_id))
        db.set_score(f"agoda:{source_id}", LeadScore(score=score, tier=tier))  # type: ignore[arg-type]
    db.upsert_listing(listing("4"))
    assert [lead.lead_id for lead in db.list_leads(tier_at_least="B")] == ["agoda:1", "agoda:2"]
    assert [lead.lead_id for lead in db.list_leads()][-1] == "agoda:4"


def test_contacts_come_back_best_first(db: Registry) -> None:
    db.upsert_listing(listing())
    db.replace_contacts(
        "agoda:1",
        [
            Contact(email="jane@villa.test", kind="named", score=40),
            Contact(email="Stay@Villa.test", kind="generic", score=90, mx_ok=True),
        ],
    )
    contacts = db.contacts_for("agoda:1")
    assert [c.email for c in contacts] == ["stay@villa.test", "jane@villa.test"]
    assert contacts[0].mx_ok is True and contacts[1].mx_ok is None


def test_sent_counts_respect_the_time_window_and_domain(db: Registry) -> None:
    db.upsert_listing(listing("1"))
    db.upsert_listing(listing("2"))
    now = utcnow()
    for lead_id, address, sent_at in (
        ("agoda:1", "stay@villa.test", now - timedelta(hours=2)),
        ("agoda:2", "info@other.test", now - timedelta(hours=30)),
    ):
        message_id = db.add_message(
            OutreachMessage(lead_id=lead_id, channel="email", to_address=address, body_text="hi")
        )
        db.update_message(message_id, status="sent", sent_at=sent_at)
    since = now - timedelta(hours=24)
    assert db.sent_count_since(since) == 1
    assert db.sent_count_since(since, domain="villa.test") == 1
    assert db.sent_count_since(since, domain="other.test") == 0


def test_was_contacted_follows_the_address_across_leads(db: Registry) -> None:
    db.upsert_listing(listing("1"))
    db.upsert_listing(listing("2"))
    message_id = db.add_message(
        OutreachMessage(
            lead_id="agoda:1", channel="email", to_address="owner@group.test", body_text="hi"
        )
    )
    assert db.was_contacted("agoda:1") is False
    db.update_message(message_id, status="sent", sent_at=utcnow())
    assert db.was_contacted("agoda:1") is True
    assert db.was_contacted("agoda:2") is False
    assert db.was_contacted("agoda:2", address="Owner@Group.test") is True


def test_suppression_covers_an_address_or_a_whole_domain(db: Registry) -> None:
    db.suppress("Owner@Villa.test", "opted out")
    db.suppress("@chain.test", "asked for no contact")
    assert db.suppression_reason("owner@villa.test") == "opted out"
    assert db.suppression_reason("other@villa.test") is None
    assert db.suppression_reason("anyone@chain.test") == "asked for no contact"
    assert db.unsuppress("owner@villa.test") is True
    assert db.suppression_reason("owner@villa.test") is None


def test_update_message_rejects_unknown_columns(db: Registry) -> None:
    db.upsert_listing(listing())
    message_id = db.add_message(OutreachMessage(lead_id="agoda:1", channel="email", body_text="x"))
    with pytest.raises(ValueError, match="unknown message columns"):
        db.update_message(message_id, lead_id="agoda:2")


def test_tour_steps_count_attempts_and_keep_output(db: Registry, tmp_path: Path) -> None:
    config = TourConfig(
        slug="villa-one",
        title="Villa One",
        scenes=[TourScene(id="pool", title="Pool", source="1.jpg")],
    )
    tour = db.create_tour("tour-1", config, str(tmp_path))
    assert tour.status == "queued" and db.get_step("tour-1", "build").status == "pending"
    db.set_step("tour-1", "build", "running", count_attempt=True)
    db.set_step("tour-1", "build", "failed", error="ffmpeg missing")
    db.set_step("tour-1", "build", "running", count_attempt=True)
    db.set_step("tour-1", "build", "done", output={"files": 12})
    step = db.get_step("tour-1", "build")
    assert (step.status, step.attempts, step.error, step.output) == ("done", 2, None, {"files": 12})
    assert step.started_at is not None and step.finished_at is not None
    assert db.get_tour("villa-one") is not None
