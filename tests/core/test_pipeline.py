"""Pipeline rules: stage movement, discovery filters, enrichment outcomes, preview confirmation."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from staylens import pipeline
from staylens.app import App
from staylens.config import AppConfig
from staylens.fetch.http import HttpFetcher
from staylens.fetch.throttle import HostThrottle
from staylens.schemas.common import utcnow
from staylens.schemas.leads import LeadRecord, LeadStage, Listing, Photo, PreviewRecord, SearchQuery

CONTACT_PAGE = (
    "<html><head><title>Villa Kayu Raja</title></head><body>"
    '<a href="mailto:reservations@kayuraja.test">Book</a>'
    '<a href="mailto:privacy@kayuraja.test">Privacy</a>' + "x" * 1200 + "</body></html>"
)


@pytest.fixture
def app(tmp_path: Path) -> Iterator[App]:
    cfg = AppConfig.model_validate(
        {
            "paths": {"workspace": str(tmp_path / "workspace")},
            "enrich": {"verify_mx": False, "max_pages": 1},
            "hosting": {"base_domain": "example.com", "verify_timeout_s": 25},
        }
    )
    with App(cfg) as loaded:
        yield loaded


def site(app: App, pages: dict[str, str]) -> None:
    """Serve ``pages`` (path -> HTML) for every host through the app's fetcher."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = pages.get(request.url.path)
        return httpx.Response(200, text=body) if body is not None else httpx.Response(404)

    app.__dict__["http"] = HttpFetcher(
        app.cfg, transport=httpx.MockTransport(handler), throttle=HostThrottle(0, 0)
    )


def add_lead(app: App, source_id: str = "7", **fields: object) -> LeadRecord:
    base: dict[str, object] = {
        "source": "agoda",
        "source_id": source_id,
        "url": f"https://www.agoda.com/p/{source_id}",
        "name": "Villa Kayu Raja",
        "property_type": "villa",
        "detail_fetched": True,
        "photos": [Photo(url=f"https://img.test/{n}.jpg") for n in range(9)],
    }
    app.db.upsert_listing(Listing.model_validate({**base, **fields}))
    lead = app.db.get_lead(f"agoda:{source_id}")
    assert lead is not None
    return lead


def stage_of(app: App, lead: LeadRecord) -> LeadStage:
    fresh = app.db.get_lead(lead.lead_id)
    assert fresh is not None
    return fresh.stage


def test_a_lead_never_moves_back_to_an_earlier_stage(app: App) -> None:
    lead = add_lead(app)
    app.db.set_stage(lead.lead_id, "published")
    published = app.db.get_lead(lead.lead_id)
    assert published is not None
    pipeline.advance_stage(app, published, "contactable")
    assert stage_of(app, lead) == "published"
    pipeline.advance_stage(app, published, "drafted")
    assert stage_of(app, lead) == "drafted"


def test_a_later_enrichment_may_change_whether_a_lead_is_contactable(app: App) -> None:
    lead = add_lead(app)
    app.db.set_stage(lead.lead_id, "no_contact")
    current = app.db.get_lead(lead.lead_id)
    assert current is not None
    pipeline.advance_stage(app, current, "contactable")
    assert stage_of(app, lead) == "contactable"


def test_discovery_filters_drop_only_what_a_listing_states(app: App) -> None:
    query = SearchQuery(location="Bali", property_types=["villa"], min_price=200, min_stars=4)
    listing = add_lead(app).listing
    assert pipeline._matches(listing, query)
    assert not pipeline._matches(listing.model_copy(update={"property_type": "hostel"}), query)
    cheap = listing.model_copy(update={"price_per_night": 80.0, "currency": "USD"})
    assert not pipeline._matches(cheap, query)
    other_currency = listing.model_copy(update={"price_per_night": 80.0, "currency": "EUR"})
    assert pipeline._matches(other_currency, query)
    assert not pipeline._matches(listing.model_copy(update={"star_rating": 3.0}), query)
    assert pipeline._matches(listing.model_copy(update={"property_type": None}), query)


def test_enrichment_finds_the_business_address_and_makes_the_lead_contactable(app: App) -> None:
    site(app, {"/": CONTACT_PAGE})
    lead = add_lead(app, website="https://kayuraja.test/")

    outcome = pipeline.enrich_lead(app, lead, None)

    assert outcome.website == "https://kayuraja.test/" and outcome.contacts == 1
    assert [c.email for c in app.db.contacts_for(lead.lead_id)] == ["reservations@kayuraja.test"]
    assert stage_of(app, lead) == "contactable"
    enriched = app.db.get_lead(lead.lead_id)
    assert enriched is not None and enriched.score is not None
    assert "business address found" in " ".join(enriched.score.reasons)


def test_a_booking_channel_link_is_not_crawled_as_the_propertys_website(app: App) -> None:
    site(app, {"/": CONTACT_PAGE})
    lead = add_lead(app, website="https://www.booking.com/hotel/id/kayu-raja.html")

    outcome = pipeline.enrich_lead(app, lead, None)

    assert outcome.website is None and outcome.contacts == 0
    assert "no own website found" in outcome.note
    assert stage_of(app, lead) == "no_contact"


def test_an_unreachable_website_leaves_the_lead_without_contact_and_says_why(app: App) -> None:
    site(app, {})
    lead = add_lead(app, website="https://kayuraja.test/")

    outcome = pipeline.enrich_lead(app, lead, None)

    assert outcome.contacts == 0 and "website:" in outcome.note
    assert stage_of(app, lead) == "no_contact"


def preview(lead: LeadRecord, token: str) -> PreviewRecord:
    return PreviewRecord(
        lead_id=lead.lead_id,
        token=token,
        url=f"https://view.example.com/{token}/",
        expires_at=utcnow() + timedelta(days=21),
    )


def test_previews_are_confirmed_once_they_answer(app: App) -> None:
    first, second = add_lead(app, "1"), add_lead(app, "2")
    for lead in (first, second):
        app.db.set_stage(lead.lead_id, "media_ready")
    records = [preview(first, "aaaaaaaaaaaa"), preview(second, "bbbbbbbbbbbb")]
    for record in records:
        app.db.put_preview(record)
    answers = {records[0].url: [True], records[1].url: [False, False, True]}
    slept: list[float] = []

    live = pipeline.confirm_previews(
        app, records, sleep=slept.append, check=lambda url: answers[url].pop(0)
    )

    assert live == {first.lead_id, second.lead_id}
    assert slept == [10.0, 10.0]
    assert stage_of(app, first) == stage_of(app, second) == "published"
    stored = app.db.get_preview(second.lead_id)
    assert stored is not None and stored.published_at is not None


def test_a_preview_that_never_answers_stays_unpublished_after_the_timeout(app: App) -> None:
    lead = add_lead(app)
    app.db.set_stage(lead.lead_id, "media_ready")
    record = preview(lead, "cccccccccccc")
    app.db.put_preview(record)
    slept: list[float] = []

    live = pipeline.confirm_previews(app, [record], sleep=slept.append, check=lambda _url: False)

    assert live == set()
    assert sum(slept) == pytest.approx(30.0)
    stored = app.db.get_preview(lead.lead_id)
    assert stored is not None and stored.published_at is None
    assert stage_of(app, lead) == "media_ready"
