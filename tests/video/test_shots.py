"""Which shots each film variant shows."""

from __future__ import annotations

from staylens.config import load_config
from staylens.schemas.leads import Listing
from staylens.schemas.media import LocalPhoto, Shot, Storyboard
from staylens.video.render import shots_in
from staylens.video.storyboard import heuristic_storyboard

LABELS = ["Arrival", "Living room", "Kitchen", "Bedroom", "Bathroom", "Garden", "Pool"]


def board(count: int) -> Storyboard:
    shots = [Shot(photo=n, room="other", label=label) for n, label in enumerate(LABELS[:count])]
    return Storyboard(title="Villa Test", shots=shots)


def labels(count: int, variant: str, **video: int) -> list[str]:
    cfg = load_config(None, {"video": video})
    return [shot.label for shot in shots_in(board(count), cfg, variant)]  # type: ignore[arg-type]


def test_teaser_opens_the_walk_and_ends_on_the_closing_highlight() -> None:
    assert labels(7, "teaser", teaser_shots=4) == ["Arrival", "Living room", "Kitchen", "Pool"]
    assert labels(7, "teaser", teaser_shots=2) == ["Arrival", "Pool"]


def test_a_short_storyboard_is_shown_whole_in_the_teaser() -> None:
    assert labels(3, "teaser", teaser_shots=5) == ["Arrival", "Living room", "Kitchen"]


def test_teaser_closes_on_the_last_shot_of_the_full_film_not_of_the_storyboard() -> None:
    assert labels(7, "full", full_shots=5) == LABELS[:5]
    assert labels(7, "teaser", teaser_shots=3, full_shots=5) == [
        "Arrival",
        "Living room",
        "Bathroom",
    ]


def photo(index: int, caption: str | None) -> LocalPhoto:
    return LocalPhoto(
        index=index,
        path=f"photos/{index:02d}.jpg",
        url=f"https://img.test/{index}.jpg",
        width=1600,
        height=1067,
        caption=caption,
    )


LISTING = Listing(source="agoda", source_id="1", url="https://www.agoda.com/p/1", name="Villa Test")


def test_floor_plans_and_maps_are_not_shots_without_a_model() -> None:
    photos = [
        photo(0, "Bedroom"),
        photo(1, "One-Bedroom Villa with Private Pool - Room plan"),
        photo(2, "Swimming pool"),
        photo(3, "Floor plan"),
        photo(4, "Living room"),
        photo(5, "Location map"),
    ]
    board = heuristic_storyboard(LISTING, photos, load_config(None, {}))
    assert sorted(shot.photo for shot in board.shots) == [0, 2, 4]


def test_when_too_few_real_views_remain_every_photo_is_used() -> None:
    photos = [photo(0, "Bedroom"), photo(1, "Floor plan"), photo(2, "Map"), photo(3, "Pool")]
    board = heuristic_storyboard(LISTING, photos, load_config(None, {}))
    assert len(board.shots) == 4
