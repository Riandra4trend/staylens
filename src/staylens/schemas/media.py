"""Media contracts: downloaded photos, the storyboard (edit decisions) and rendered videos.

The storyboard is the single source of editorial truth for both products: the overview video
renders its shots, and the virtual tour reuses their order and labels as scenes.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from staylens.schemas.common import Model
from staylens.schemas.leads import RoomKind

Motion = Literal["pan_right", "pan_left", "tilt_up", "tilt_down", "push_in", "pull_out"]
VideoVariant = Literal["teaser", "full"]


class LocalPhoto(Model):
    """A photo downloaded into the lead's workspace and probed with ffprobe."""

    index: int = Field(ge=0, description="Stable position in the lead's photo set")
    path: str = Field(description="Path relative to the lead directory, forward slashes")
    url: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    caption: str | None = None
    room: RoomKind | None = None


class Shot(Model):
    photo: int = Field(ge=0, description="LocalPhoto.index")
    room: RoomKind
    label: str = Field(min_length=1, max_length=40, description="Scene name, e.g. 'Infinity pool'")
    caption: str = Field(default="", max_length=70, description="On-screen line for the video")
    motion: Motion = "pan_right"
    duration_s: float = Field(default=3.5, ge=1.5, le=8.0)


class Storyboard(Model):
    title: str = Field(min_length=1, max_length=60)
    tagline: str = Field(default="", max_length=90)
    closing_line: str = Field(default="", max_length=90)
    shots: list[Shot] = Field(min_length=1)
    source: Literal["llm", "heuristic"] = "heuristic"

    @model_validator(mode="after")
    def _unique_photos(self) -> Storyboard:
        used = [shot.photo for shot in self.shots]
        if len(set(used)) != len(used):
            raise ValueError("a photo may appear in only one shot")
        return self


class RenderedVideo(Model):
    variant: VideoVariant
    aspect: str = Field(description="'16:9' or '9:16'")
    path: str = Field(description="Path relative to the lead directory")
    poster_path: str
    duration_s: float
    width: int
    height: int
    size_bytes: int
