"""What the operator or the owner tells about a property beyond its photos.

A brief is optional. It gives the film and the tour context no photo carries: what the
property is like, what each photo shows and what lies around the camera where the photo ends
(which the 360 spheres have to generate), and a floor plan that places the photos. It is kept
in ``<lead dir>/brief.json``; the floor plan image is copied next to it.
"""

from __future__ import annotations

from pydantic import Field, field_validator, model_validator

from staylens.schemas.common import Model


class PhotoNote(Model):
    """Notes on one photo, matched by its index (``LocalPhoto.index``, shown by `leads show`
    and on the contact sheet) or by the address it was added from (a file given to `add`)."""

    photo: int | None = Field(default=None, ge=0, description="LocalPhoto.index")
    source: str | None = Field(default=None, description="Photo URL or file URI it came from")
    room: str | None = Field(default=None, max_length=40, description="Scene name")
    caption: str | None = Field(
        default=None, max_length=70, description="Line under it in the film"
    )
    note: str | None = Field(
        default=None,
        max_length=600,
        description="What lies around the camera beyond the photo: left, right, behind",
    )
    outdoor: bool | None = None
    hfov: float | None = Field(
        default=None, ge=40, le=140, description="Horizontal field of view of the photo"
    )
    plan: tuple[float, float] | None = Field(
        default=None, description="Where the camera stood on the floor plan, 0..1 from left/top"
    )

    @model_validator(mode="after")
    def _names_a_photo(self) -> PhotoNote:
        if self.photo is None and self.source is None:
            raise ValueError("a photo note needs the photo's number or its file")
        return self

    @field_validator("plan")
    @classmethod
    def _on_the_plan(cls, value: tuple[float, float] | None) -> tuple[float, float] | None:
        if value is not None and not all(0.0 <= part <= 1.0 for part in value):
            raise ValueError("plan must be two fractions between 0 and 1")
        return value


class LeadBrief(Model):
    prompt: str | None = Field(
        default=None, max_length=2000, description="About the property, in the operator's words"
    )
    layout: str | None = Field(
        default=None, description="Floor plan image, relative to the lead directory"
    )
    layout_note: str | None = Field(
        default=None, max_length=1500, description="The layout in words: floors, rooms, openings"
    )
    follow_order: bool = Field(
        default=False,
        description="Film and tour show the noted photos in the order of the notes, with their "
        "names, instead of a selection planned from the photos",
    )
    notes: list[PhotoNote] = Field(default_factory=list)

    def note_for(self, index: int, source: str) -> PhotoNote | None:
        """The note on the photo with this index or address; a note by number wins."""
        by_number = next((note for note in self.notes if note.photo == index), None)
        return by_number or next((note for note in self.notes if note.source == source), None)
