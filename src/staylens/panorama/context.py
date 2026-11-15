"""What lies around the camera beyond each photo, for generating its 360 sphere.

The image model completes a sphere from one photo and a prompt. The prompt is only as good as
what is known about the rest of the space, and three sources know something:

- the owner's notes in the brief (``PhotoNote``): they win wherever they say something;
- the model of the reasoning engine, which looks at all photos at once (the contact sheet) and
  at the floor plan, so it can describe the far side of a room another photo shows, and place
  each camera on the plan;
- the room kind, which decides indoors or outdoors when nothing else does.

Where nobody knows what is behind the camera, the description asks for the plain continuation
of what is visible rather than invented features; the tour labels generated scenes either way.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field

from staylens.config import AppConfig
from staylens.errors import ReasoningError
from staylens.panorama.prompt import Directions
from staylens.reasoning.engine import ReasoningEngine
from staylens.schemas.brief import LeadBrief
from staylens.schemas.common import LenientModel
from staylens.schemas.leads import Listing, RoomKind
from staylens.schemas.media import LocalPhoto, Shot
from staylens.sources.common import classify_room
from staylens.video.photos import contact_sheet

log = logging.getLogger(__name__)

TASK = "scene_context"
OUTDOOR_ROOMS: frozenset[RoomKind] = frozenset({"exterior", "pool", "garden", "view"})
DIRECTION_MAX = 100  # per direction; the five with their labels fit SURROUNDINGS_MAX
SURROUNDINGS_MAX = 600  # TourScene.surroundings
PROPERTY_CONTEXT_MAX = 900
DESCRIPTION_EXCERPT = 600

SYSTEM_PROMPT = (
    "You prepare 360-degree views of holiday properties. Each listed photo becomes the centre "
    "of a full sphere that an image model completes; you describe what surrounds the camera "
    "so the completion matches the real property. You state what the photos, the floor plan "
    "and the owner show, and you never invent features. Answer with one JSON object."
)


class SceneFacts(LenientModel):
    photo: int = Field(description="Photo index from the list")
    outdoor: bool = Field(description="True when the photo was taken outside")
    left: str = Field(description=f"At most {DIRECTION_MAX} characters: left of the photo")
    right: str = Field(description=f"At most {DIRECTION_MAX} characters: right of the photo")
    behind: str = Field(description=f"At most {DIRECTION_MAX} characters: behind the camera")
    below: str = Field(description=f"At most {DIRECTION_MAX} characters: the floor or ground")
    above: str = Field(description=f"At most {DIRECTION_MAX} characters: the ceiling or sky")
    plan_x: float | None = Field(
        default=None, description="Camera position on the floor plan, fraction of its width"
    )
    plan_y: float | None = Field(
        default=None, description="Camera position on the floor plan, fraction of its height"
    )


class ScenesPlan(LenientModel):
    scenes: list[SceneFacts]


@dataclass(frozen=True)
class SceneInfo:
    """What the sphere of one photo is generated from, beyond the photo itself."""

    outdoor: bool
    surroundings: str
    plan_position: tuple[float, float] | None
    hfov: float | None
    directions: Directions | None = None  # from the reasoning model, when it answered


def _clean(text: str | None) -> str:
    return " ".join((text or "").split())


def _cut(text: str, limit: int) -> str:
    text = _clean(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(",.;:") + "…"


def _sentences(*parts: str) -> str:
    """``parts`` as one text, each ending as a sentence so they do not run together."""
    kept = [_clean(part) for part in parts if _clean(part)]
    return " ".join(part if part[-1] in ".!?…" else part + "." for part in kept)


def property_context(listing: Listing, brief: LeadBrief | None) -> str:
    """The property in a few sentences for the image model: the owner's words first."""
    parts: list[str] = []
    if brief is not None and brief.prompt:
        parts.append(brief.prompt)
    if brief is not None and brief.layout_note:
        parts.append("Layout: " + _clean(brief.layout_note))
    place = ", ".join(part for part in (listing.city, listing.region) if part)
    kind = listing.property_type or "property"
    if place:
        parts.append(f"A {kind} in {place}")
    if listing.description and not parts:
        parts.append(_cut(listing.description, DESCRIPTION_EXCERPT))
    return _cut(_sentences(*parts), PROPERTY_CONTEXT_MAX)


def _room(photo: LocalPhoto, shot: Shot | None) -> RoomKind:
    if shot is not None:
        return shot.room
    return photo.room or classify_room(photo.caption) or "other"


def build_prompt(
    listing: Listing,
    scenes: Sequence[tuple[LocalPhoto, Shot]],
    brief: LeadBrief | None,
    *,
    with_plan: bool,
) -> str:
    facts = [f"Name: {listing.name}"]
    if listing.property_type:
        facts.append(f"Type: {listing.property_type}")
    place = ", ".join(part for part in (listing.city, listing.region, listing.country_code) if part)
    if place:
        facts.append(f"Location: {place}")
    if listing.description:
        facts.append("Description (excerpt): " + _cut(listing.description, DESCRIPTION_EXCERPT))
    if brief is not None and brief.prompt:
        facts.append("The owner about the property: " + _clean(brief.prompt))
    if brief is not None and brief.layout_note:
        facts.append("The owner about the layout: " + _clean(brief.layout_note))
    rows = []
    for photo, shot in scenes:
        note = brief.note_for(photo.index, photo.url) if brief is not None else None
        owner = _clean(note.note) if note is not None and note.note else "-"
        rows.append(f"{photo.index} | {shot.label} | {shot.room} | {owner}")
    plan_text = (
        "- `plan_x`, `plan_y`: the last attached image is the floor plan. Give where the camera "
        "stood on it, as fractions of the plan's width and height from its top-left corner, "
        "judged from what the photo shows and where that room is on the plan; null when you "
        "cannot tell.\n"
        if with_plan
        else "- `plan_x`, `plan_y`: there is no floor plan; always null.\n"
    )
    return (
        "## Property\n" + "\n".join(facts) + "\n\n"
        "## Scenes (photo index | scene name | room | owner's note on what is around it)\n"
        + "\n".join(rows)
        + "\n\n"
        "The first attached image is a contact sheet of all the property's photos; the number on "
        "each tile is the photo index.\n\n"
        "## Task\n"
        "Return one entry per scene listed above, with the same photo index.\n"
        "- `outdoor`: true when the photo was taken outside (garden, lawn, pool deck, street, "
        "an open terrace), false inside a room.\n"
        "- `left`, `right`, `behind`, `below`, `above`: at most "
        f"{DIRECTION_MAX} characters each on what surrounds the camera beyond the photo's "
        "edges, one direction each: to the left of the photo, to its right, behind the camera, "
        "the floor or ground, the ceiling or sky. Each direction is painted on its own, so name "
        "what is there (walls, doors, windows, built-in furniture, plants, the surfaces and "
        "light) and mention a room's main piece of furniture (a bed, a sofa, a dining table) "
        "only in the one direction where it stands. Use what other photos show of the same "
        "space, the floor plan and the owner's note. Where nothing shows it, describe the plain "
        "continuation of what is visible (the same walls, floor, windows and light) instead of "
        "inventing furniture, rooms or views. No people and no text in the scene.\n"
        + plan_text
        + "- Write in English."
    )


def _problems(plan: ScenesPlan, wanted: set[int], with_plan: bool) -> list[str]:
    problems: list[str] = []
    seen = [scene.photo for scene in plan.scenes]
    if sorted(seen) != sorted(wanted):
        problems.append(
            f"give exactly one entry for each of the photos {sorted(wanted)}; you gave {seen}"
        )
    for scene in plan.scenes:
        for name in ("left", "right", "behind", "below", "above"):
            if len(_clean(getattr(scene, name))) > DIRECTION_MAX:
                problems.append(
                    f"photo {scene.photo}: {name} must have at most {DIRECTION_MAX} characters"
                )
        for name, value in (("plan_x", scene.plan_x), ("plan_y", scene.plan_y)):
            if value is None:
                continue
            if not with_plan:
                problems.append(f"photo {scene.photo}: {name} must be null without a floor plan")
            elif not 0.0 <= value <= 1.0:
                problems.append(f"photo {scene.photo}: {name} must be between 0 and 1")
        if (scene.plan_x is None) != (scene.plan_y is None):
            problems.append(f"photo {scene.photo}: give both plan_x and plan_y, or neither")
    return problems


def _ask_model(
    listing: Listing,
    scenes: Sequence[tuple[LocalPhoto, Shot]],
    photos: list[LocalPhoto],
    brief: LeadBrief | None,
    engine: ReasoningEngine,
    cfg: AppConfig,
    lead_dir: Path,
) -> dict[int, SceneFacts]:
    layout = lead_dir / brief.layout if brief is not None and brief.layout else None
    with_plan = layout is not None and layout.is_file()
    images = [contact_sheet(photos, lead_dir, cfg)]
    if with_plan and layout is not None:
        images.append(layout)
    wanted = {photo.index for photo, _ in scenes}
    try:
        result = engine.call(
            TASK,
            SYSTEM_PROMPT,
            build_prompt(listing, scenes, brief, with_plan=with_plan),
            ScenesPlan,
            validate=lambda plan: _problems(plan, wanted, with_plan),
            images=images,
            lead_id=listing.lead_id,
        )
    except ReasoningError as exc:
        log.warning(
            "%s: scene context by %s failed (%s: %s); using the notes and room kinds",
            listing.lead_id,
            engine.backend_name,
            type(exc).__name__,
            exc,
        )
        return {}
    log.info(
        "%s: scene context by %s (%d scenes, %s)",
        listing.lead_id,
        engine.backend_name,
        len(result.value.scenes),
        "cached" if result.cache_hit else f"{result.attempts} attempt(s)",
    )
    return {scene.photo: scene for scene in result.value.scenes}


def scene_infos(
    listing: Listing,
    photos: list[LocalPhoto],
    shots: Sequence[Shot],
    brief: LeadBrief | None,
    engine: ReasoningEngine | None,
    cfg: AppConfig,
    lead_dir: Path,
) -> dict[int, SceneInfo]:
    """For each shot's photo (by index): indoors or out, what surrounds the camera, where it
    stood on the floor plan and the photo's field of view when the owner gave one."""
    by_index = {photo.index: photo for photo in photos}
    scenes = [(by_index[shot.photo], shot) for shot in shots if shot.photo in by_index]
    model: dict[int, SceneFacts] = {}
    if scenes and engine is not None and engine.is_llm and engine.can_see_images:
        model = _ask_model(listing, scenes, photos, brief, engine, cfg, lead_dir)
    has_plan = brief is not None and brief.layout is not None
    infos: dict[int, SceneInfo] = {}
    for photo, shot in scenes:
        note = brief.note_for(photo.index, photo.url) if brief is not None else None
        facts = model.get(photo.index)
        if note is not None and note.outdoor is not None:
            outdoor = note.outdoor
        elif facts is not None:
            outdoor = facts.outdoor
        else:
            outdoor = _room(photo, shot) in OUTDOOR_ROOMS
        told = _clean(note.note) if note is not None else ""
        directions = _directions(facts) if facts is not None else None
        seen = _seen(directions, outdoor=outdoor) if directions is not None else ""
        surroundings = _cut(_sentences(told, seen), SURROUNDINGS_MAX)
        position: tuple[float, float] | None = note.plan if note is not None else None
        if (
            position is None
            and has_plan
            and facts is not None
            and facts.plan_x is not None
            and facts.plan_y is not None
        ):
            position = (facts.plan_x, facts.plan_y)
        infos[photo.index] = SceneInfo(
            outdoor=outdoor,
            surroundings=surroundings,
            plan_position=position,
            hfov=note.hfov if note is not None else None,
            directions=directions,
        )
    return infos


def _directions(facts: SceneFacts) -> Directions:
    return Directions(
        left=_clean(facts.left),
        right=_clean(facts.right),
        behind=_clean(facts.behind),
        below=_clean(facts.below),
        above=_clean(facts.above),
    )


def _seen(directions: Directions, *, outdoor: bool) -> str:
    """The directions as one description, for prompts that take the whole sphere at once."""
    labelled = (
        ("Left: ", directions.left),
        ("Right: ", directions.right),
        ("Behind the camera: ", directions.behind),
        ("Ground: " if outdoor else "Floor: ", directions.below),
        ("Sky: " if outdoor else "Ceiling: ", directions.above),
    )
    return _sentences(*(label + text for label, text in labelled if text))
