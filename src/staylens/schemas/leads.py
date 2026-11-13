"""Leads: one normalized ``Listing`` per property per source, plus the contacts found for it.

Every source adapter (OTA or Google Maps) emits ``Listing`` objects, so scoring, media and
outreach never depend on where a lead came from.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal

from pydantic import Field, field_validator

from staylens.schemas.common import Model, utcnow

SourceName = Literal["agoda", "booking", "airbnb", "google_maps", "manual"]
PropertyType = Literal[
    "villa", "apartment", "hotel", "resort", "guesthouse", "house", "hostel", "other"
]
RoomKind = Literal[
    "exterior",
    "pool",
    "living",
    "dining",
    "kitchen",
    "bedroom",
    "bathroom",
    "garden",
    "view",
    "amenity",
    "other",
]
EmailKind = Literal["generic", "named", "unknown"]

LeadStage = Literal[
    "new",  # discovered, summary data only
    "detailed",  # detail page read (photos, description)
    "no_contact",  # enrichment ran, no usable email
    "contactable",  # at least one usable email
    "media_ready",  # teaser video and preview tour built
    "published",  # preview page is live
    "drafted",  # outreach message drafted, waiting for review
    "contacted",  # first message sent
    "replied",
    "won",  # bought at least one product
    "lost",
    "opted_out",
]


class Photo(Model):
    url: str
    caption: str | None = None
    room: RoomKind | None = None
    width: int | None = None
    height: int | None = None


class Listing(Model):
    source: SourceName
    source_id: str = Field(min_length=1)
    url: str
    name: str = Field(min_length=1)
    property_type: PropertyType | None = None
    address: str | None = None
    city: str | None = None
    region: str | None = None
    country_code: str | None = Field(default=None, description="ISO 3166-1 alpha-2, upper case")
    lat: float | None = None
    lng: float | None = None
    star_rating: float | None = Field(default=None, ge=0, le=5)
    review_score: float | None = Field(default=None, ge=0, le=10, description="Normalized to 0-10")
    review_count: int | None = Field(default=None, ge=0)
    price_per_night: float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, description="ISO 4217 code of price_per_night")
    description: str | None = None
    amenities: list[str] = Field(default_factory=list)
    photos: list[Photo] = Field(default_factory=list)
    host_name: str | None = None
    phone: str | None = None
    website: str | None = None
    emails: list[str] = Field(
        default_factory=list, description="Addresses the source itself publishes for the property"
    )
    detail_fetched: bool = Field(
        default=False, description="True once the detail page was read (photos, description)"
    )
    scraped_at: datetime = Field(default_factory=utcnow)

    @field_validator("country_code")
    @classmethod
    def _upper_country(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", value):
            raise ValueError("country_code must be an ISO 3166-1 alpha-2 code")
        return value

    @property
    def lead_id(self) -> str:
        return f"{self.source}:{self.source_id}"


def lead_dir_name(lead_id: str) -> str:
    """File-system safe directory name for a lead id (``agoda:159241`` -> ``agoda-159241``)."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", lead_id).strip("-")


class Contact(Model):
    email: str
    kind: EmailKind = "unknown"
    origin: Literal["website", "source", "manual"] = "website"
    source_url: str | None = None
    score: int = 0
    mx_ok: bool | None = None

    @field_validator("email")
    @classmethod
    def _normalize(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z0-9-]{2,}", value):
            raise ValueError(f"not an email address: {value!r}")
        return value

    @property
    def domain(self) -> str:
        return self.email.rsplit("@", 1)[1]


class SearchQuery(Model):
    """What to look for. Each source maps this onto its own search parameters."""

    location: str = Field(min_length=1, description="Free text: city, area or region")
    property_types: list[PropertyType] = Field(default_factory=list)
    keywords: str | None = Field(
        default=None, description="Extra search words, e.g. 'luxury villa' on Google Maps"
    )
    limit: int = Field(default=40, ge=1, le=500)
    checkin: date | None = Field(default=None, description="Default: 30 days from today")
    nights: int = Field(default=2, ge=1, le=30)
    adults: int = Field(default=2, ge=1, le=16)
    min_price: float | None = Field(default=None, ge=0, description="Per night, in `currency`")
    min_stars: float | None = Field(default=None, ge=0, le=5)
    currency: str = "USD"
    language: str = "en"


class LeadScore(Model):
    score: float = Field(ge=0, le=100)
    tier: Literal["A", "B", "C", "D"]
    reasons: list[str] = Field(default_factory=list)


class LeadRecord(Model):
    """A listing plus everything the pipeline has decided about it."""

    listing: Listing
    stage: LeadStage = "new"
    consent: Literal["unknown", "granted", "declined"] = "unknown"
    score: LeadScore | None = None
    created_at: datetime
    updated_at: datetime

    @property
    def lead_id(self) -> str:
        return self.listing.lead_id


class MediaRecord(Model):
    lead_id: str
    kind: str = Field(description="photos | storyboard | teaser:<aspect> | full:<aspect> | tour")
    path: str = Field(description="Path relative to the workspace root")
    meta: dict[str, object] = Field(default_factory=dict)
    created_at: datetime


class PreviewRecord(Model):
    lead_id: str
    token: str
    url: str
    published_at: datetime | None = None
    expires_at: datetime
