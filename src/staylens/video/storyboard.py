"""The storyboard: which photos become shots, in what order, with which words.

Two editors produce the same ``Storyboard``. With an LLM backend one reasoning call sees the
listing facts, the numbered photo list and (when the backend can read images) a contact sheet,
and plans a walk through the property. Without one, or when that call fails for any reasoning
reason (quota, budget, an answer that never passes validation), a deterministic editor orders
the photos by room and takes its words from listing fields only. ``Storyboard.source`` records
which editor ran.

On-screen text reaches a property owner under the studio's name, so the LLM's answer is held
to facts the code can check: no prices, no ratings, no superlative or award claims, a title
that names the property. Whatever the listing's own name says is exempt (a "Best Western" may
keep its name). Rejected answers go back to the model with the reasons through the engine's
repair loop. Shot durations are set here, not by the model, so film length stays predictable.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from pathlib import Path

from pydantic import Field

from staylens.config import AppConfig
from staylens.errors import MediaError, ReasoningError
from staylens.reasoning.engine import ReasoningEngine
from staylens.schemas.brief import LeadBrief, PhotoNote
from staylens.schemas.common import LenientModel
from staylens.schemas.leads import Listing, PropertyType, RoomKind
from staylens.schemas.media import LocalPhoto, Motion, Shot, Storyboard
from staylens.sources.common import classify_room
from staylens.storage.io import write_json
from staylens.video.photos import contact_sheet

log = logging.getLogger(__name__)

STORYBOARD_FILE = "video/storyboard.json"
TASK = "storyboard"
MIN_SHOTS = 3
OPENING_SHOT_S = 4.0  # the first shot also carries the title
SHOT_S = 3.5
LABEL_MAX, CAPTION_MAX, TITLE_MAX, LINE_MAX = 40, 70, 60, 90  # the Shot / Storyboard limits
MAX_AMENITIES = 30
DESCRIPTION_EXCERPT = 900

# A walk through the property: arrive, shared rooms, private rooms, then the outdoor highlights.
WALK_ORDER: tuple[RoomKind, ...] = (
    "exterior",
    "living",
    "dining",
    "kitchen",
    "bedroom",
    "bathroom",
    "amenity",
    "other",
    "garden",
    "pool",
    "view",
)
# When there are more photos than shots, rooms are served in this order, one photo per round.
PICK_ORDER: tuple[RoomKind, ...] = (
    "pool",
    "exterior",
    "living",
    "bedroom",
    "view",
    "bathroom",
    "kitchen",
    "dining",
    "garden",
    "amenity",
    "other",
)
# "other" is absent on purpose: a photo nobody described gets a label that claims nothing.
ROOM_LABELS: dict[RoomKind, str] = {
    "exterior": "Exterior",
    "pool": "Pool",
    "living": "Living room",
    "dining": "Dining area",
    "kitchen": "Kitchen",
    "bedroom": "Bedroom",
    "bathroom": "Bathroom",
    "garden": "Garden",
    "view": "View",
    "amenity": "Facilities",
}
TYPE_LABELS: dict[PropertyType, str] = {
    "villa": "Villa",
    "apartment": "Apartment",
    "hotel": "Hotel",
    "resort": "Resort",
    "guesthouse": "Guesthouse",
    "house": "House",
    "hostel": "Hostel",
}
LANDSCAPE_MOTIONS: tuple[Motion, ...] = ("push_in", "pan_right", "pan_left", "pull_out")
PORTRAIT_MOTIONS: tuple[Motion, ...] = ("tilt_up", "tilt_down")

# Claims nobody checked. Matched as whole words, case-insensitively.
BANNED_CLAIMS: tuple[str, ...] = (
    "best",
    "finest",
    "greatest",
    "ultimate",
    "unrivalled",
    "unrivaled",
    "unmatched",
    "unbeatable",
    "unparalleled",
    "second to none",
    "world-class",
    "world class",
    "world's",
    "number one",
    "no. 1",
    "#1",
    "top-rated",
    "top rated",
    "highest-rated",
    "highest rated",
    "rated",
    "rating",
    "award",
    "awards",
    "award-winning",
    "award winning",
    "voted",
    "guaranteed",
    "cheapest",
    "lowest price",
    "most",
    "five-star",
    "five star",
)
_CLAIM_PATTERNS = tuple(
    (claim, re.compile(rf"(?<![\w]){re.escape(claim)}(?![\w])", re.IGNORECASE))
    for claim in BANNED_CLAIMS
)
_RATING_PATTERN = re.compile(
    r"\d(?:[.,]\d)?\s*/\s*(?:5|10)\b|\d(?:[.,]\d)?\s*-?\s*stars?\b", re.IGNORECASE
)
_CURRENCY_SYMBOLS = "$€£¥₹₩฿₫₱₽"
_CURRENCY_WORDS = (
    "usd|eur|gbp|idr|aud|sgd|thb|myr|php|vnd|inr|jpy|cny|rmb|aed|sar|chf|cad|nzd|hkd|krw|"
    "rp|rs|dollars?|euros?|pounds?|rupiah|baht|ringgit|rupees?|yen|dirhams?"
)
_NUMBER = r"\d[\d.,]*\s?(?:k|m|million|thousand|juta|ribu)?"
_PRICE_PATTERN = re.compile(
    rf"[{_CURRENCY_SYMBOLS}]\s?\d|\d\s?[{_CURRENCY_SYMBOLS}]"
    rf"|\b(?:{_CURRENCY_WORDS})\b\.?\s?\d|{_NUMBER}\s?\b(?:{_CURRENCY_WORDS})\b"
    rf"|{_NUMBER}\s?(?:/|per|a)\s?night",
    re.IGNORECASE,
)
# Words that say what kind of place it is, not which one: they cannot identify a property.
_GENERIC_NAME_WORDS = frozenset(
    {
        *("the", "a", "an", "and", "by", "at", "of", "in", "on", "de", "la", "le", "el"),
        *("villa", "villas", "hotel", "hotels", "resort", "resorts", "apartment", "apartments"),
        *("residence", "residences", "suite", "suites", "house", "guesthouse", "hostel"),
        *("homestay", "spa"),
    }
)

SYSTEM_PROMPT = (
    "You edit short overview films of holiday properties. Each film is cut from the property's "
    "own listing photos: every shot shows one photo while a virtual camera looks around inside "
    "it. You decide which photos become shots, their order, and the few words shown on screen. "
    "You state only what a photo shows or the listing says. Answer with one JSON object."
)


class ShotPlan(LenientModel):
    photo: int = Field(description="Index of the photo this shot uses")
    room: RoomKind
    label: str = Field(description=f"Scene name, at most {LABEL_MAX} characters")
    caption: str = Field(
        description=f"One on-screen line, at most {CAPTION_MAX} characters; may be empty"
    )
    motion: Motion


class StoryboardPlan(LenientModel):
    title: str = Field(description=f"Opening title, at most {TITLE_MAX} characters")
    tagline: str = Field(description=f"Line under the title, at most {LINE_MAX} characters")
    closing_line: str = Field(description=f"End-card line, at most {LINE_MAX} characters")
    shots: list[ShotPlan]


# ---------------------------------------------------------------- shared helpers


def _clean(text: str) -> str:
    return " ".join(text.split())


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char)).casefold()


def _tokens(text: str) -> list[str]:
    """Folded words of ``text``; apostrophes vanish so "Tony's" and "Tonys" are one word."""
    return re.findall(r"\w+", re.sub(r"['’`]", "", _fold(text)))


def _shorten(text: str, limit: int) -> str:
    """``text`` cut at a word boundary to at most ``limit`` characters."""
    text = _clean(text)
    if len(text) <= limit:
        return text
    cut = text[: limit + 1].rsplit(" ", 1)[0] if " " in text[: limit + 1] else text[:limit]
    return cut[:limit].rstrip(" ,;:-–&")


def _duration(position: int) -> float:
    return OPENING_SHOT_S if position == 0 else SHOT_S


def room_of(photo: LocalPhoto) -> RoomKind:
    """The photo's room: what the source said, else what its caption suggests, else 'other'."""
    return photo.room or classify_room(photo.caption) or "other"


# ---------------------------------------------------------------- deterministic editor


def _pick(photos: list[LocalPhoto], limit: int) -> list[LocalPhoto]:
    """At most ``limit`` photos, spread over the rooms: one photo per room per round."""
    by_room: dict[RoomKind, list[LocalPhoto]] = {room: [] for room in PICK_ORDER}
    for photo in sorted(photos, key=lambda item: item.index):
        by_room[room_of(photo)].append(photo)
    picked: list[LocalPhoto] = []
    depth = 0
    while len(picked) < min(limit, len(photos)):
        for room in PICK_ORDER:
            if depth < len(by_room[room]) and len(picked) < limit:
                picked.append(by_room[room][depth])
        depth += 1
    return picked


def _motions(photos: list[LocalPhoto]) -> list[Motion]:
    """A motion per shot that never repeats on consecutive shots of the same orientation:
    upright photos have room to tilt, wide ones to pan and push."""
    motions: list[Motion] = []
    wide = tall = 0
    for photo in photos:
        if photo.height > photo.width:
            motions.append(PORTRAIT_MOTIONS[tall % len(PORTRAIT_MOTIONS)])
            tall += 1
        else:
            motions.append(LANDSCAPE_MOTIONS[wide % len(LANDSCAPE_MOTIONS)])
            wide += 1
    return motions


def _location(listing: Listing) -> str:
    parts: list[str] = []
    for part in (listing.city, listing.region):
        if part and part.strip() and _fold(part.strip()) not in {_fold(seen) for seen in parts}:
            parts.append(part.strip())
    return ", ".join(parts)


# Captions of pictures that are not a view of the property. The model drops these by looking
# at them; without a model the caption is all there is to go by.
_NOT_A_VIEW = re.compile(
    r"\b(?:floor ?plans?|room plan|site plan|layout|maps?|logo|certificate|menu)\b", re.IGNORECASE
)


def is_view(photo: LocalPhoto) -> bool:
    return not (photo.caption and _NOT_A_VIEW.search(photo.caption))


def heuristic_storyboard(listing: Listing, photos: list[LocalPhoto], cfg: AppConfig) -> Storyboard:
    """The storyboard built without a model: photos in walk order, words from listing fields."""
    views = [photo for photo in photos if is_view(photo)]
    picked = _pick(views if len(views) >= MIN_SHOTS else photos, cfg.video.full_shots)
    picked.sort(key=lambda photo: (WALK_ORDER.index(room_of(photo)), photo.index))
    kind = TYPE_LABELS.get(listing.property_type) if listing.property_type else None
    unknown_label = f"The {kind.lower()}" if kind else "The property"
    shots: list[Shot] = []
    for position, (photo, motion) in enumerate(zip(picked, _motions(picked), strict=True)):
        room = room_of(photo)
        caption = _clean(photo.caption or "")
        if caption and len(caption) <= LABEL_MAX:
            label, line = caption, ""
        else:
            label = ROOM_LABELS.get(room, unknown_label)
            line = _shorten(caption, CAPTION_MAX)
        shots.append(
            Shot(
                photo=photo.index,
                room=room,
                label=label,
                caption=line,
                motion=motion,
                duration_s=_duration(position),
            )
        )
    city = (listing.city or "").strip()
    location = _location(listing)
    tagline = f"{kind} in {city}" if kind and city else kind or location
    return Storyboard(
        title=_shorten(listing.name, TITLE_MAX),
        tagline=_shorten(tagline, LINE_MAX),
        closing_line=_shorten(location, LINE_MAX),
        shots=shots,
        source="heuristic",
    )


# ---------------------------------------------------------------- LLM editor


def build_prompt(
    listing: Listing,
    photos: list[LocalPhoto],
    cfg: AppConfig,
    *,
    with_sheet: bool,
    brief: LeadBrief | None = None,
) -> str:
    most = min(cfg.video.full_shots, len(photos))
    facts = [f"Name: {listing.name}"]
    if listing.property_type:
        facts.append(f"Type: {listing.property_type}")
    place = ", ".join(part for part in (listing.city, listing.region, listing.country_code) if part)
    if place:
        facts.append(f"Location: {place}")
    if listing.amenities:
        facts.append("Listed amenities: " + "; ".join(listing.amenities[:MAX_AMENITIES]))
    if listing.description:
        facts.append("Description (excerpt): " + _shorten(listing.description, DESCRIPTION_EXCERPT))
    rows = []
    for photo in sorted(photos, key=lambda item: item.index):
        shape = "upright" if photo.height > photo.width else "wide"
        caption = _clean(photo.caption or "") or "-"
        rows.append(
            f"{photo.index} | {photo.width}x{photo.height} {shape} | "
            f"{photo.room or classify_room(photo.caption) or '-'} | {caption}"
        )
    sheet = (
        "The attached contact sheet shows every photo; the number on each tile is the photo "
        "index. Judge the pictures by looking at them.\n\n"
        if with_sheet
        else ""
    )
    owner = ""
    if brief is not None and (brief.prompt or brief.layout_note or brief.notes):
        lines = []
        if brief.prompt:
            lines.append("About the property: " + _shorten(brief.prompt, DESCRIPTION_EXCERPT))
        if brief.layout_note:
            lines.append("Layout: " + _shorten(brief.layout_note, DESCRIPTION_EXCERPT))
        by_source = {photo.url: photo.index for photo in photos}
        for note in brief.notes:
            index = note.photo if note.photo is not None else by_source.get(note.source or "")
            if index is None:
                continue
            words = " | ".join(
                _clean(part) for part in (note.room, note.caption, note.note) if part
            )
            if words:
                lines.append(f"Photo {index}: {words}")
        owner = (
            "## From the owner (room names, captions and notes; use their room names for "
            "the photos they named, and their facts over your guesses)\n"
            + "\n".join(lines)
            + "\n\n"
        )
    return (
        "## Listing\n" + "\n".join(facts) + "\n\n"
        "## Photos (index | size | room hint from the source | source caption)\n"
        + "\n".join(rows)
        + "\n\n"
        + owner
        + sheet
        + "## Task\n"
        f"Plan the film: choose between {MIN_SHOTS} and {most} shots.\n"
        "- Order them as a walk through the property: arrival and exterior first, then shared "
        "spaces (living, dining, kitchen), then bedrooms and bathrooms, and close on the "
        "highlight: pool, garden or view.\n"
        "- Use each photo at most once. Leave out near-duplicates and pictures that are not "
        "views of the place: floor plans, maps, logos, text-heavy images.\n"
        "- `photo` is the photo index from the list. `room` is what the shot shows.\n"
        f"- `label` is the heading shown at the bottom of the shot: the scene's name in at "
        f'most {LABEL_MAX} characters, e.g. "Poolside terrace". `caption` is a smaller line '
        f"under it, at most {CAPTION_MAX} characters, that adds something the label does not "
        "say; use an empty string when there is nothing to add.\n"
        "- `motion` is the camera move: pan_right or pan_left across a wide room, tilt_up or "
        "tilt_down for an upright photo or a tall space, push_in towards a focal point, "
        "pull_out to reveal a scene. Vary it; no two consecutive shots with the same motion.\n"
        f"- `title` (at most {TITLE_MAX} characters) opens the film and must contain the "
        "property name as written above, or a clear short form of it when the name is long. "
        f"`tagline` (at most {LINE_MAX} characters) is shown under the title. The end card "
        f"shows the title again with `closing_line` (at most {LINE_MAX} characters) under "
        "it, so neither line should repeat the name; the location makes a good closing "
        "line.\n"
        "- Facts only. Words may name what a photo shows or what the listing states. Never "
        "invent amenities, awards, prices, ratings or review scores, and make no superlative "
        "claims (best, finest, most ..., top-rated, world-class, award-winning).\n"
        "- Write in English."
    )


def names_property(title: str, name: str) -> bool:
    """True when ``title`` contains the property name or a clear short form of it: the first
    two words of the name that identify it (generic words such as 'villa' or 'the' do not),
    in order."""
    title_tokens = _tokens(title)
    name_tokens = _tokens(name)
    if not name_tokens:
        return True
    if "".join(name_tokens) in "".join(title_tokens):
        return True
    distinctive = [token for token in name_tokens if token not in _GENERIC_NAME_WORDS]
    wanted = (distinctive or name_tokens)[:2]
    start = 0
    for token in wanted:
        try:
            start = title_tokens.index(token, start) + 1
        except ValueError:
            return False
    return True


def _without_name(text: str, name: str) -> str:
    """``text`` with occurrences of the property name removed, so a claim word inside the
    listing's own name is not held against the text."""
    pattern = r"\W+".join(re.escape(token) for token in re.findall(r"\w+", name))
    return re.sub(pattern, " ", text, flags=re.IGNORECASE) if pattern else text


def claim_problems(where: str, text: str, name: str) -> list[str]:
    """Unverifiable claims in one piece of on-screen text, in plain words."""
    problems: list[str] = []
    checked = _without_name(text, name)
    if _PRICE_PATTERN.search(checked):
        problems.append(f"{where} states a price or currency amount; remove it")
    if _RATING_PATTERN.search(checked):
        problems.append(f"{where} states a rating; remove it")
    for claim, pattern in _CLAIM_PATTERNS:
        if pattern.search(checked):
            problems.append(f"{where} makes an unverifiable claim ({claim!r}); rephrase it")
            break
    return problems


def plan_problems(
    plan: StoryboardPlan, listing: Listing, photos: list[LocalPhoto], cfg: AppConfig
) -> list[str]:
    """Everything wrong with an LLM storyboard, phrased so the model can correct it."""
    problems: list[str] = []
    most = min(cfg.video.full_shots, len(photos))
    if not MIN_SHOTS <= len(plan.shots) <= most:
        problems.append(
            f"the film needs between {MIN_SHOTS} and {most} shots, you gave {len(plan.shots)}"
        )
    known = {photo.index for photo in photos}
    used: set[int] = set()
    for number, shot in enumerate(plan.shots, start=1):
        where = f"shot {number}"
        if shot.photo not in known:
            problems.append(f"{where} uses photo {shot.photo}, which is not in the photo list")
        elif shot.photo in used:
            problems.append(f"{where} reuses photo {shot.photo}; a photo may appear only once")
        used.add(shot.photo)
        label, caption = _clean(shot.label), _clean(shot.caption)
        if not 1 <= len(label) <= LABEL_MAX:
            problems.append(
                f"{where} label must have 1 to {LABEL_MAX} characters, it has {len(label)}"
            )
        if len(caption) > CAPTION_MAX:
            problems.append(
                f"{where} caption must have at most {CAPTION_MAX} characters, it has {len(caption)}"
            )
        problems += claim_problems(f"{where} label", label, listing.name)
        problems += claim_problems(f"{where} caption", caption, listing.name)
    title = _clean(plan.title)
    if not 1 <= len(title) <= TITLE_MAX:
        problems.append(f"title must have 1 to {TITLE_MAX} characters, it has {len(title)}")
    if not names_property(title, listing.name):
        problems.append(f"title must contain the property name {listing.name!r} or a short form")
    for where, text in (
        ("title", title),
        ("tagline", _clean(plan.tagline)),
        ("closing_line", _clean(plan.closing_line)),
    ):
        if where != "title" and len(text) > LINE_MAX:
            problems.append(f"{where} must have at most {LINE_MAX} characters, it has {len(text)}")
        problems += claim_problems(where, text, listing.name)
    return problems


def _from_plan(plan: StoryboardPlan) -> Storyboard:
    shots = []
    for position, shot in enumerate(plan.shots):
        label, caption = _clean(shot.label), _clean(shot.caption)
        shots.append(
            Shot(
                photo=shot.photo,
                room=shot.room,
                label=label,
                # a caption that only repeats the heading would put the same words up twice
                caption="" if _fold(caption) == _fold(label) else caption,
                motion=shot.motion,
                duration_s=_duration(position),
            )
        )
    return Storyboard(
        title=_clean(plan.title),
        tagline=_clean(plan.tagline),
        closing_line=_clean(plan.closing_line),
        shots=shots,
        source="llm",
    )


# ---------------------------------------------------------------- entry point


def brief_storyboard(
    listing: Listing, photos: list[LocalPhoto], brief: LeadBrief, cfg: AppConfig
) -> Storyboard | None:
    """The storyboard the owner laid out: the noted photos in the order of the notes, with
    their room names and captions. None when fewer than ``MIN_SHOTS`` notes match a photo."""
    by_index = {photo.index: photo for photo in photos}
    by_source = {photo.url: photo for photo in photos}
    picked: list[tuple[LocalPhoto, PhotoNote]] = []
    for note in brief.notes:
        if note.photo is not None:
            photo = by_index.get(note.photo)
        else:
            photo = by_source.get(note.source or "")
        if photo is None or any(photo.index == seen.index for seen, _ in picked):
            continue
        picked.append((photo, note))
    picked = picked[: cfg.video.full_shots]
    if len(picked) < MIN_SHOTS:
        return None
    base = heuristic_storyboard(listing, [photo for photo, _ in picked], cfg)
    kind = TYPE_LABELS.get(listing.property_type) if listing.property_type else None
    unknown_label = f"The {kind.lower()}" if kind else "The property"
    motions = _motions([photo for photo, _ in picked])
    shots: list[Shot] = []
    for position, ((photo, note), motion) in enumerate(zip(picked, motions, strict=True)):
        named = _clean(note.room or "")
        room = classify_room(named) or room_of(photo)
        shots.append(
            Shot(
                photo=photo.index,
                room=room,
                label=_shorten(named, LABEL_MAX) or ROOM_LABELS.get(room, unknown_label),
                caption=_shorten(note.caption or "", CAPTION_MAX),
                motion=motion,
                duration_s=_duration(position),
            )
        )
    return base.model_copy(update={"shots": shots, "source": "brief"})


def build_storyboard(
    listing: Listing,
    photos: list[LocalPhoto],
    engine: ReasoningEngine | None,
    cfg: AppConfig,
    lead_dir: Path,
    brief: LeadBrief | None = None,
) -> Storyboard:
    """Plan the film for ``listing`` and write it to ``lead_dir/video/storyboard.json``. A
    brief that fixes the order (``follow_order``) is followed as it is; otherwise its notes
    go to the model as the owner's words."""
    if not photos:
        raise MediaError(f"{listing.lead_id}: a storyboard needs photos, there are none")
    storyboard: Storyboard | None = None
    if brief is not None and brief.follow_order:
        storyboard = brief_storyboard(listing, photos, brief, cfg)
        if storyboard is not None:
            log.info(
                "%s: storyboard from the brief (%d shots)", listing.lead_id, len(storyboard.shots)
            )
    if storyboard is None and engine is not None and engine.is_llm:
        with_sheet = engine.can_see_images
        images = [contact_sheet(photos, lead_dir, cfg)] if with_sheet else []
        try:
            result = engine.call(
                TASK,
                SYSTEM_PROMPT,
                build_prompt(listing, photos, cfg, with_sheet=with_sheet, brief=brief),
                StoryboardPlan,
                validate=lambda plan: plan_problems(plan, listing, photos, cfg),
                images=images,
                lead_id=listing.lead_id,
            )
        except ReasoningError as exc:
            log.warning(
                "%s: storyboard by %s failed (%s: %s); using the deterministic storyboard",
                listing.lead_id,
                engine.backend_name,
                type(exc).__name__,
                exc,
            )
        else:
            storyboard = _from_plan(result.value)
            log.info(
                "%s: storyboard by %s (%d shots, %s)",
                listing.lead_id,
                engine.backend_name,
                len(storyboard.shots),
                "cached" if result.cache_hit else f"{result.attempts} attempt(s)",
            )
    if storyboard is None:
        storyboard = heuristic_storyboard(listing, photos, cfg)
        log.info("%s: deterministic storyboard (%d shots)", listing.lead_id, len(storyboard.shots))
    write_json(lead_dir / STORYBOARD_FILE, storyboard.model_dump(mode="json"))
    return storyboard
