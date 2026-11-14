"""Briefs: a property given by its listing address or by photos from disk, with the context
the photos cannot carry.

``add`` takes either form on the command line or as one YAML file::

    name: Serenity Villa                 # needed for photos from disk
    location: Dago, Bandung, Indonesia
    type: villa
    photos: foto                         # a folder (images in name order) or a list:
    # photos:
    #   - file: foto/depan.jpg
    #     room: Front lawn               # scene name in the film and the tour
    #     caption: Pine trees all round  # line under it in the film
    #     note: The gate is behind the camera, the carport on the left
    #     outdoor: true
    #     plan: [0.48, 0.92]             # where the camera stood on the floor plan
    url: https://www.airbnb.com/rooms/48024346   # instead of photos
    notes:                               # with url: by photo number (see `leads show`)
      11: {room: Main bedroom, note: The ensuite door is behind the camera}
    prompt: |
      Modern two-storey villa among pine trees...
    layout: denah.jpg                    # floor plan image
    layout_note: Ground floor living, dining and kitchen in one space; bedrooms upstairs

Paths in the file are relative to the file. Photos listed one by one keep their order: the
film and the tour follow it (``follow_order``) unless the file says otherwise.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import Field, ValidationError, model_validator

from staylens.config import load_yaml
from staylens.errors import ConfigError
from staylens.schemas.brief import LeadBrief, PhotoNote
from staylens.schemas.common import Model
from staylens.schemas.leads import Listing, Photo, PropertyType
from staylens.storage.io import read_json, write_json
from staylens.tour.draft import slugify

BRIEF_FILE = "brief.json"
LAYOUT_DIR = "brief"
IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})


class BriefPhoto(Model):
    file: str
    room: str | None = Field(default=None, max_length=40)
    caption: str | None = Field(default=None, max_length=70)
    note: str | None = Field(default=None, max_length=600)
    outdoor: bool | None = None
    hfov: float | None = Field(default=None, ge=40, le=140)
    plan: tuple[float, float] | None = None


class BriefNote(Model):
    room: str | None = Field(default=None, max_length=40)
    caption: str | None = Field(default=None, max_length=70)
    note: str | None = Field(default=None, max_length=600)
    outdoor: bool | None = None
    hfov: float | None = Field(default=None, ge=40, le=140)
    plan: tuple[float, float] | None = None


class BriefFile(Model):
    """The YAML a brief is written in."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    url: str | None = None
    location: str | None = Field(default=None, max_length=120)
    type: PropertyType | None = None
    photos: str | list[BriefPhoto] | None = None
    notes: dict[int, BriefNote] = Field(default_factory=dict)
    prompt: str | None = Field(default=None, max_length=2000)
    layout: str | None = None
    layout_note: str | None = Field(default=None, max_length=1500)
    follow_order: bool | None = None

    @model_validator(mode="after")
    def _one_source(self) -> BriefFile:
        if (self.url is None) == (self.photos is None):
            raise ValueError("give either url or photos")
        if self.photos is not None and not self.name:
            raise ValueError("photos from disk need a name for the property")
        return self


@dataclass
class BriefInput:
    """Everything `add` was given, before the lead exists. Photo notes from disk are keyed by
    file URI, notes on listing photos by photo number."""

    url: str | None = None
    name: str | None = None
    location: str | None = None
    property_type: PropertyType | None = None
    files: list[Path] = field(default_factory=list)
    brief: LeadBrief = field(default_factory=LeadBrief)
    layout: Path | None = None


def load_brief(lead_dir: Path) -> LeadBrief | None:
    path = lead_dir / BRIEF_FILE
    if not path.is_file():
        return None
    try:
        return LeadBrief.model_validate(read_json(path))
    except (ValueError, ValidationError) as exc:
        raise ConfigError(f"{path} is not a valid brief: {exc}") from exc


def save_brief(lead_dir: Path, brief: LeadBrief) -> None:
    lead_dir.mkdir(parents=True, exist_ok=True)
    write_json(lead_dir / BRIEF_FILE, brief.model_dump(mode="json", exclude_defaults=True))


def photo_files(paths: list[Path]) -> list[Path]:
    """Image files in ``paths``: files as given, folders expanded to their images in name
    order. ConfigError for a path that does not exist or holds no image."""
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            found = sorted(
                (item for item in path.iterdir() if item.suffix.lower() in IMAGE_SUFFIXES),
                key=lambda item: item.name.lower(),
            )
            if not found:
                raise ConfigError(f"{path} holds no .jpg, .png or .webp image")
            files += found
        elif path.is_file():
            if path.suffix.lower() not in IMAGE_SUFFIXES:
                raise ConfigError(f"{path} is not a .jpg, .png or .webp image")
            files.append(path)
        else:
            raise ConfigError(f"{path} does not exist")
    unique: dict[Path, None] = {}
    for item in files:
        unique.setdefault(item.resolve(), None)
    return list(unique)


def file_source(path: Path) -> str:
    """The address a photo from disk is known by (``Photo.url``, ``PhotoNote.source``)."""
    return path.resolve().as_uri()


def read_brief_file(path: Path) -> BriefInput:
    """A brief YAML file as `add` input. ConfigError when it cannot be used."""
    try:
        data = load_yaml(path.read_text(encoding="utf-8"))
        parsed = BriefFile.model_validate(data or {})
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    except (ValueError, ValidationError) as exc:
        raise ConfigError(f"{path} is not a valid brief: {exc}") from exc
    base = path.parent
    notes: list[PhotoNote] = []
    files: list[Path] = []
    follow = parsed.follow_order
    if isinstance(parsed.photos, str):
        files = photo_files([base / parsed.photos])
    elif parsed.photos is not None:
        files = photo_files([base / item.file for item in parsed.photos])
        if len(files) != len(parsed.photos):
            raise ConfigError(f"{path} lists a photo twice")
        follow = True if follow is None else follow
    try:
        if isinstance(parsed.photos, list):
            for item, resolved in zip(parsed.photos, files, strict=True):
                extra = item.model_dump(exclude={"file"}, exclude_none=True)
                if extra:
                    notes.append(PhotoNote(source=file_source(resolved), **extra))
        for number, note in parsed.notes.items():
            notes.append(PhotoNote(photo=number, **note.model_dump(exclude_none=True)))
    except (ValueError, ValidationError) as exc:
        raise ConfigError(f"{path} is not a valid brief: {exc}") from exc
    layout = base / parsed.layout if parsed.layout else None
    return BriefInput(
        url=parsed.url,
        name=parsed.name,
        location=parsed.location,
        property_type=parsed.type,
        files=files,
        brief=LeadBrief(
            prompt=parsed.prompt,
            layout_note=parsed.layout_note,
            follow_order=bool(follow),
            notes=notes,
        ),
        layout=layout,
    )


def note_from_option(text: str, files: list[Path]) -> PhotoNote:
    """``--note`` value ``KEY=TEXT``: KEY is a photo number or the name of a given photo file."""
    key, separator, note = text.partition("=")
    key, note = key.strip(), note.strip()
    if not separator or not key or not note:
        raise ConfigError(f"--note {text!r}: write it as NUMBER=text or FILE=text")
    if key.isdigit():
        return PhotoNote(photo=int(key), note=note)
    matches = [item for item in files if item.name.lower() == key.lower()]
    if len(matches) != 1:
        raise ConfigError(f"--note {text!r}: {key!r} is not one of the photo files given")
    return PhotoNote(source=file_source(matches[0]), note=note)


def manual_listing(
    name: str, files: list[Path], location: str | None, property_type: PropertyType | None
) -> Listing:
    """The listing of a property given as photos from disk."""
    source_id = slugify(name) or "property"
    if not files:
        raise ConfigError(f"no photos given for {name!r}")
    return Listing(
        source="manual",
        source_id=source_id,
        url=files[0].parent.resolve().as_uri(),
        name=name,
        property_type=property_type,
        city=location,
        photos=[Photo(url=file_source(item), caption=item.stem) for item in files],
        detail_fetched=True,
    )


def merge_brief(old: LeadBrief | None, new: LeadBrief) -> LeadBrief:
    """``new`` laid over ``old``: values it sets replace, notes on the same photo are merged."""
    if old is None:
        return new
    notes = list(old.notes)
    for note in new.notes:
        same = next(
            (
                position
                for position, known in enumerate(notes)
                if (note.photo is not None and known.photo == note.photo)
                or (note.source is not None and known.source == note.source)
            ),
            None,
        )
        if same is None:
            notes.append(note)
        else:
            merged = notes[same].model_dump(exclude_none=True) | note.model_dump(exclude_none=True)
            notes[same] = PhotoNote.model_validate(merged)
    return LeadBrief(
        prompt=new.prompt or old.prompt,
        layout=new.layout or old.layout,
        layout_note=new.layout_note or old.layout_note,
        follow_order=new.follow_order or old.follow_order,
        notes=notes,
    )


def store_layout(lead_dir: Path, layout: Path) -> str:
    """Copy the floor plan into the lead directory; returns its path relative to it."""
    if not layout.is_file() or layout.suffix.lower() not in IMAGE_SUFFIXES:
        raise ConfigError(f"the floor plan {layout} must be a .jpg, .png or .webp image")
    target_dir = lead_dir / LAYOUT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    for stale in target_dir.glob("layout.*"):
        stale.unlink()
    target = target_dir / f"layout{layout.suffix.lower()}"
    shutil.copyfile(layout, target)
    return f"{LAYOUT_DIR}/{target.name}"
