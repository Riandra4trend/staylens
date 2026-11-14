"""Draft a ``TourConfig`` from a lead: the storyboard's shot order becomes the walk.

Listing photos carry no spatial information, so the generated tour is a guided sequence: each
scene gets an arrow to the next and to the previous scene, and the scene list lets visitors
jump anywhere. Arrow positions are nominal; the site builder moves them inside each photo's
viewable range. An owner who supplies real 360 panoramas and tells where the doors are gets a
spatial tour through the same config format.
"""

from __future__ import annotations

import re
import unicodedata

from staylens.config import AppConfig
from staylens.schemas.leads import Listing
from staylens.schemas.media import LocalPhoto, Storyboard
from staylens.schemas.tour import (
    SLUG_MAX,
    SLUG_MIN,
    TourConfig,
    TourContact,
    TourLink,
    TourOwner,
    TourScene,
)

NEXT_YAW, PREVIOUS_YAW, ARROW_PITCH = 24.0, -24.0, -8.0


def slugify(text: str, *, max_length: int = SLUG_MAX) -> str:
    """Lower-case a-z0-9 words joined by single hyphens; '' when nothing usable remains."""
    folded = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(ch for ch in folded if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug[:max_length].strip("-")


def default_slug(listing: Listing) -> str:
    """Slug suggested for a property: its name, padded with the source id when too short."""
    slug = slugify(listing.name)
    if len(slug) < SLUG_MIN:
        slug = (
            slugify(f"{listing.name} {listing.source_id}") or f"stay-{slugify(listing.source_id)}"
        )
    return slug


def _scene_id(label: str, position: int, used: set[str]) -> str:
    base = slugify(label, max_length=32) or "scene"
    candidate = base if base not in used else f"{base}-{position + 1}"
    while candidate in used:
        candidate = f"{candidate}x"
    used.add(candidate)
    return candidate


def config_from_lead(
    listing: Listing,
    photos: list[LocalPhoto],
    storyboard: Storyboard,
    cfg: AppConfig,
    *,
    slug: str,
    preview: bool,
    max_scenes: int | None = None,
    owner: TourOwner | None = None,
    contact: TourContact | None = None,
    subtitle: str | None = None,
) -> TourConfig:
    """Tour over the storyboard's shots. Scene sources are the photos' paths relative to the
    lead directory, which is the media root to build with. ``subtitle`` replaces the
    storyboard's tagline."""
    by_index = {photo.index: photo for photo in photos}
    shots = [shot for shot in storyboard.shots if shot.photo in by_index]
    if max_scenes is not None:
        shots = shots[:max_scenes]
    used: set[str] = set()
    ids = [_scene_id(shot.label, position, used) for position, shot in enumerate(shots)]
    scenes: list[TourScene] = []
    for position, shot in enumerate(shots):
        links: list[TourLink] = []
        if position + 1 < len(shots):
            links.append(
                TourLink(
                    to=ids[position + 1],
                    yaw=NEXT_YAW,
                    pitch=ARROW_PITCH,
                    label=shots[position + 1].label,
                )
            )
        if position > 0:
            links.append(
                TourLink(
                    to=ids[position - 1],
                    yaw=PREVIOUS_YAW,
                    pitch=ARROW_PITCH,
                    label=shots[position - 1].label,
                )
            )
        scenes.append(
            TourScene(
                id=ids[position],
                title=shot.label,
                kind="flat",
                source=by_index[shot.photo].path,
                links=links,
            )
        )
    place = ", ".join(part for part in (listing.city, listing.region) if part) or None
    return TourConfig(
        slug=slug,
        title=listing.name[:80],
        subtitle=(subtitle or storyboard.tagline or place or None),
        description=(listing.description or "")[:1200] or None,
        preview=preview,
        scenes=scenes,
        contact=contact or TourContact(),
        owner=owner,
        lead_id=listing.lead_id,
    )
