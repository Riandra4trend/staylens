"""Scene context: what each 360 sphere is generated from beyond its photo."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from staylens.config import AppConfig, load_config
from staylens.panorama.context import property_context, scene_infos
from staylens.panorama.prompt import Directions
from staylens.reasoning.base import BackendResponse, ReasoningBackend, ReasoningRequest
from staylens.reasoning.engine import ReasoningEngine
from staylens.schemas.brief import LeadBrief, PhotoNote
from staylens.schemas.leads import Listing, RoomKind
from staylens.schemas.media import LocalPhoto, Shot
from staylens.storage.db import Registry


class ScriptedBackend(ReasoningBackend):
    name = "scripted"
    supports_images = True

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.requests: list[ReasoningRequest] = []

    def available(self) -> tuple[bool, str]:
        return True, "scripted"

    def default_model(self) -> str | None:
        return "scripted-1"

    def complete(self, request: ReasoningRequest, workdir: Path) -> BackendResponse:
        self.requests.append(request)
        answer = self.answers.pop(0)
        return BackendResponse(data=answer, text=json.dumps(answer))


LISTING = Listing(
    source="airbnb",
    source_id="1",
    url="https://www.airbnb.com/rooms/1",
    name="Serenity Villa",
    property_type="villa",
    city="Cimenyan",
    region="West Java",
)


def photo(index: int, room: RoomKind | None = None) -> LocalPhoto:
    return LocalPhoto(
        index=index,
        path=f"photos/{index:02d}.jpg",
        url=f"https://img.example/{index}.jpg",
        width=2048,
        height=1365,
        room=room,
    )


def shot(index: int, room: RoomKind, label: str) -> Shot:
    return Shot(photo=index, room=room, label=label)


PHOTOS = [photo(0, "exterior"), photo(1, "bedroom"), photo(2, "living")]
SHOTS = [
    shot(0, "exterior", "Front lawn"),
    shot(1, "bedroom", "Main bedroom"),
    shot(2, "living", "Lounge"),
]


def facts(photo: int, outdoor: bool, **directions: str) -> dict[str, Any]:
    """One scene as the reasoning model answers it; directions it leaves out are empty."""
    sides = dict.fromkeys(("left", "right", "behind", "below", "above"), "")
    return {"photo": photo, "outdoor": outdoor, **sides, **directions}


@pytest.fixture
def cfg() -> AppConfig:
    return load_config(None, {})


def engine(tmp_path: Path, backend: ScriptedBackend, cfg: AppConfig) -> ReasoningEngine:
    return ReasoningEngine(
        cfg.reasoning, Registry(tmp_path / "t.db"), tmp_path / "work", backend=backend
    )


def test_without_a_model_the_room_decides_and_the_notes_are_all_there_is(
    cfg: AppConfig, tmp_path: Path
) -> None:
    brief = LeadBrief(
        notes=[
            PhotoNote(photo=1, note="Bathroom door behind the camera", hfov=100, plan=(0.2, 0.4)),
            PhotoNote(photo=2, outdoor=True),
        ]
    )

    infos = scene_infos(LISTING, PHOTOS, SHOTS, brief, None, cfg, tmp_path)

    assert [infos[index].outdoor for index in (0, 1, 2)] == [True, False, True]
    assert infos[1].surroundings == "Bathroom door behind the camera."
    assert (infos[1].hfov, infos[1].plan_position) == (100, (0.2, 0.4))
    assert infos[0].surroundings == "" and infos[0].plan_position is None
    assert infos[1].directions is None  # nothing per direction without the model


@pytest.mark.media
def test_the_owner_wins_and_the_model_fills_in_what_the_notes_leave_open(
    cfg: AppConfig, tmp_path: Path
) -> None:
    from staylens.media.ffmpeg import run_ffmpeg

    (tmp_path / "photos").mkdir()
    for item in PHOTOS:
        run_ffmpeg(
            "ffmpeg",
            ["-f", "lavfi", "-i", "color=c=teal:s=400x266", "-frames:v", "1", item.path],
            cwd=tmp_path,
        )
    (tmp_path / "brief").mkdir()
    run_ffmpeg(
        "ffmpeg",
        ["-f", "lavfi", "-i", "color=c=white:s=300x200", "-frames:v", "1", "brief/layout.png"],
        cwd=tmp_path,
    )
    brief = LeadBrief(
        prompt="Modern villa among pine trees",
        layout="brief/layout.png",
        notes=[
            PhotoNote(photo=0, outdoor=False),  # the owner knows better than the photo
            PhotoNote(photo=1, note="Ensuite door behind the camera", plan=(0.9, 0.1)),
        ],
    )
    backend = ScriptedBackend(
        {
            "scenes": [
                {**facts(0, True, below="Lawn", above="Sky over pines"), "plan_x": 0.5,
                 "plan_y": 0.95},
                {**facts(1, False, left="White wardrobe", below="Wood floor"), "plan_x": 0.3,
                 "plan_y": 0.3},
                {**facts(2, False, behind="Open stair"), "plan_x": None, "plan_y": None},
            ]
        }
    )  # fmt: skip

    infos = scene_infos(
        LISTING, PHOTOS, SHOTS, brief, engine(tmp_path, backend, cfg), cfg, tmp_path
    )

    request = backend.requests[0]
    assert len(request.images) == 2  # the contact sheet and the floor plan
    assert "Modern villa among pine trees" in request.prompt
    assert "1 | Main bedroom | bedroom | Ensuite door behind the camera" in request.prompt
    assert infos[0].outdoor is False and infos[0].plan_position == (0.5, 0.95)
    # Said with the labels of the outdoor=False the owner gave: floor and ceiling, not sky.
    assert infos[0].surroundings == "Floor: Lawn. Ceiling: Sky over pines."
    assert infos[1].surroundings == (
        "Ensuite door behind the camera. Left: White wardrobe. Floor: Wood floor."
    )
    assert infos[1].directions == Directions(left="White wardrobe", below="Wood floor")
    assert infos[1].plan_position == (0.9, 0.1)
    assert infos[2].plan_position is None
    assert infos[2].surroundings == "Behind the camera: Open stair."


def test_the_property_context_puts_the_owners_words_first() -> None:
    brief = LeadBrief(prompt="Two-storey villa, pine forest", layout_note="Bedrooms upstairs")

    assert property_context(LISTING, brief) == (
        "Two-storey villa, pine forest. Layout: Bedrooms upstairs. A villa in Cimenyan, West Java."
    )
    assert property_context(LISTING, None) == "A villa in Cimenyan, West Java."
