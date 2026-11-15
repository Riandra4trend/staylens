"""Virtual tour contracts.

``TourConfig`` is the order form: what an operator (or the pipeline, for a preview) submits.
``TourManifest`` is what the site builder writes as ``tour.json`` next to the processed images
and what the browser viewer reads. Angles are degrees; yaw grows to the right, pitch upwards.

Scene images come in two kinds:
- ``flat``: an ordinary photo. The builder reprojects it onto the part of a sphere it covers,
  so visitors can look around inside the photo's field of view with correct perspective.
- ``equirect``: a full 360 x 180 degree panorama (2:1), shown as a complete sphere.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from staylens.schemas.common import Model, utcnow

SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SLUG_MIN, SLUG_MAX = 3, 40
COLOR_PATTERN = r"^#[0-9a-fA-F]{6}$"
SceneKind = Literal["flat", "equirect"]
TourLocale = Literal["en", "id"]


class TourLink(Model):
    """An arrow inside a scene that walks to another scene."""

    to: str = Field(description="Target scene id")
    yaw: float = Field(ge=-180, le=180)
    pitch: float = Field(default=-12.0, ge=-90, le=90)
    label: str | None = Field(default=None, max_length=60)


class TourHotspot(Model):
    """An information marker inside a scene."""

    yaw: float = Field(ge=-180, le=180)
    pitch: float = Field(default=0.0, ge=-90, le=90)
    title: str = Field(min_length=1, max_length=60)
    text: str | None = Field(default=None, max_length=400)


class TourScene(Model):
    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=40)
    title: str = Field(min_length=1, max_length=60)
    kind: SceneKind = "flat"
    source: str = Field(description="Image path relative to the media root, or an https URL")
    hfov: float | None = Field(
        default=None,
        ge=30,
        le=140,
        description="Horizontal field of view of a flat photo; None = tour.default_flat_hfov",
    )
    links: list[TourLink] = Field(default_factory=list)
    hotspots: list[TourHotspot] = Field(default_factory=list)
    initial_yaw: float = Field(default=0.0, ge=-180, le=180)
    initial_pitch: float = Field(default=0.0, ge=-90, le=90)
    generated: bool = Field(
        default=False,
        description="A sphere whose areas outside the original photo were generated",
    )
    plan_position: tuple[float, float] | None = Field(
        default=None, description="Where the camera stood on the floor plan, as 0..1 fractions"
    )
    outdoor: bool | None = Field(default=None, description="For generating the surroundings")
    surroundings: str | None = Field(
        default=None,
        max_length=600,
        description="What lies around the camera beyond the photo, for generating it; never "
        "published",
    )

    @field_validator("plan_position")
    @classmethod
    def _on_the_plan(cls, value: tuple[float, float] | None) -> tuple[float, float] | None:
        if value is not None and not all(0.0 <= part <= 1.0 for part in value):
            raise ValueError("plan_position must be two fractions between 0 and 1")
        return value


class TourBranding(Model):
    primary_color: str = Field(default="#0F766E", pattern=COLOR_PATTERN)
    accent_color: str = Field(default="#F59E0B", pattern=COLOR_PATTERN)
    background_color: str = Field(default="#0B1220", pattern=COLOR_PATTERN)
    logo: str | None = Field(
        default=None, description="PNG/JPEG/WebP/SVG path relative to the media root"
    )


class TourContact(Model):
    cta_label: str = Field(default="Book this stay", max_length=40)
    booking_url: str | None = None
    whatsapp: str | None = Field(default=None, description="Digits with country code, no '+'")
    email: str | None = None
    website: str | None = None

    @field_validator("booking_url", "website")
    @classmethod
    def _https_only(cls, value: str | None) -> str | None:
        if value is not None and not re.match(r"^https?://", value):
            raise ValueError("must be an http(s) URL")
        return value

    @field_validator("whatsapp")
    @classmethod
    def _digits(cls, value: str | None) -> str | None:
        if value is None:
            return None
        digits = re.sub(r"[^\d]", "", value)
        if not 8 <= len(digits) <= 15:
            raise ValueError("whatsapp must be a phone number with country code")
        return digits


class TourOwner(Model):
    """Who bought the tour. Never written to the public manifest."""

    name: str = Field(min_length=1, max_length=120)
    email: str


class TourConfig(Model):
    id: str | None = Field(
        default=None, description="UUID v4 written once by the provisioner; identifies its repos"
    )
    slug: str = Field(description="Sub-domain label: <slug>.<hosting.base_domain>")
    title: str = Field(min_length=1, max_length=80)
    subtitle: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=1200)
    locale: TourLocale = "en"
    preview: bool = Field(
        default=False, description="Preview banner, noindex and a call to order instead of book"
    )
    scenes: list[TourScene] = Field(min_length=1, max_length=60)
    start_scene: str | None = None
    branding: TourBranding = Field(default_factory=TourBranding)
    contact: TourContact = Field(default_factory=TourContact)
    autorotate: bool = True
    owner: TourOwner | None = None
    lead_id: str | None = Field(default=None, description="Lead this tour was built for, if any")
    plan: str | None = Field(
        default=None,
        description="Floor plan image (PNG/JPEG/WebP) relative to the media root, shown as a map "
        "with the scenes that have a plan_position",
    )
    ai_360: bool = Field(
        default=False,
        description="Before building, turn every flat scene into a full 360 sphere whose "
        "surroundings are generated (panorama.*); the scenes are marked as generated",
    )
    context: str | None = Field(
        default=None,
        max_length=2000,
        description="What the generator should know about the property; never published",
    )

    @field_validator("slug")
    @classmethod
    def _slug_shape(cls, value: str) -> str:
        if not SLUG_MIN <= len(value) <= SLUG_MAX or not SLUG_PATTERN.fullmatch(value):
            raise ValueError(
                f"slug must be {SLUG_MIN}-{SLUG_MAX} characters of a-z, 0-9 and single hyphens"
            )
        return value

    @model_validator(mode="after")
    def _graph_is_closed(self) -> TourConfig:
        ids = [scene.id for scene in self.scenes]
        if len(set(ids)) != len(ids):
            raise ValueError("scene ids must be unique")
        known = set(ids)
        if self.start_scene is not None and self.start_scene not in known:
            raise ValueError(f"start_scene {self.start_scene!r} is not a scene id")
        for scene in self.scenes:
            for link in scene.links:
                if link.to not in known:
                    raise ValueError(f"scene {scene.id!r} links to unknown scene {link.to!r}")
                if link.to == scene.id:
                    raise ValueError(f"scene {scene.id!r} links to itself")
        return self


class PanoData(Model):
    """Where the scene image sits on the full 360 x 180 degree sphere, in pixels of that sphere."""

    full_width: int = Field(gt=0)
    full_height: int = Field(gt=0)
    cropped_width: int = Field(gt=0)
    cropped_height: int = Field(gt=0)
    cropped_x: int = Field(ge=0)
    cropped_y: int = Field(ge=0)


class ManifestScene(Model):
    id: str
    title: str
    kind: SceneKind
    image: str = Field(description="URL relative to tour.json")
    thumb: str
    pano: PanoData
    yaw_range: tuple[float, float] | None = Field(
        default=None, description="Viewable yaw limits in degrees; None = full circle"
    )
    pitch_range: tuple[float, float] | None = None
    links: list[TourLink] = Field(default_factory=list)
    hotspots: list[TourHotspot] = Field(default_factory=list)
    initial_yaw: float = 0.0
    initial_pitch: float = 0.0
    generated: bool = Field(
        default=False, description="Only the photo area is real; the viewer says so"
    )
    plan_position: tuple[float, float] | None = None


class ManifestPlan(Model):
    """The floor plan shown as a map: image URL relative to tour.json and its pixel size."""

    image: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class ManifestBranding(Model):
    primary_color: str
    accent_color: str
    background_color: str
    logo: str | None = None


class TourManifest(Model):
    schema_version: Literal[1] = 1
    id: str
    slug: str
    title: str
    subtitle: str | None = None
    description: str | None = None
    locale: TourLocale = "en"
    preview: bool = False
    start_scene: str
    scenes: list[ManifestScene]
    branding: ManifestBranding
    contact: TourContact
    autorotate: bool = True
    plan: ManifestPlan | None = None
    generated_at: datetime = Field(default_factory=utcnow)


# offline: taken off the web by `tours offline`; its order, build and repository are kept and
# `tours provision` (same version) or `tours order --replace` (rebuilt) bring it back.
TourStatus = Literal["queued", "provisioning", "live", "failed", "offline"]
StepStatus = Literal["pending", "running", "done", "failed", "skipped"]


class TourStep(Model):
    key: str
    status: StepStatus = "pending"
    attempts: int = 0
    error: str | None = None
    output: dict[str, object] = Field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class TourRecord(Model):
    tour_id: str
    slug: str
    lead_id: str | None = None
    status: TourStatus = "queued"
    config: TourConfig
    media_root: str = Field(description="Directory the scene sources are resolved against")
    repo: str | None = Field(default=None, description="owner/name of the private repository")
    hostname: str | None = None
    error: str | None = None
    created_at: datetime
    updated_at: datetime
    live_at: datetime | None = None
