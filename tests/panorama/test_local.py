"""The local generator: its geometry and view loop with a fake painter instead of the GPU
model, and the replacement of the model's process with fake processes."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from staylens.errors import MediaError
from staylens.panorama.canvas import photo_projection, photo_vfov
from staylens.panorama.local import (
    OOM_ATTEMPTS,
    VIEWS,
    DiffusersInpainter,
    Serve,
    View,
    _fill,
    complete_sphere,
    project_view,
    render_view,
    view_prompt,
)
from staylens.panorama.prompt import Directions, SceneContext

np = pytest.importorskip("numpy")
# At the top of tests/, so the spawned model process imports it under the same name.
model_processes = pytest.importorskip("model_processes")

ROOM = SceneContext(title="Main bedroom", outdoor=False, surroundings="a wardrobe to the left")
GARDEN = SceneContext(title="Garden", outdoor=True)


def compass_sphere(width: int = 720) -> Any:
    """A sphere coloured by direction: four 90 degree quarters of longitude (blue, green, red,
    yellow from the left edge), white above 60 degrees, black below -60."""
    height = width // 2
    sphere = np.zeros((height, width, 3), dtype=np.float32)
    quarter = width // 4
    for index, colour in enumerate([(0, 0, 255), (0, 255, 0), (255, 0, 0), (255, 255, 0)]):
        sphere[:, index * quarter : (index + 1) * quarter] = colour
    sphere[: height // 6] = 255
    sphere[-(height // 6) :] = 0
    return sphere


def centre(image: Any) -> tuple[int, ...]:
    rows, cols = image.shape[:2]
    return tuple(int(np.rint(v)) for v in image[rows // 2, cols // 2])


@pytest.mark.parametrize(
    ("view", "expected"),
    [
        (View(45.0, 0.0, 40.0, "right"), (255, 0, 0)),
        (View(-45.0, 0.0, 40.0, "left"), (0, 255, 0)),
        (View(135.0, 0.0, 40.0, "behind"), (255, 255, 0)),
        (View(-135.0, 0.0, 40.0, "behind"), (0, 0, 255)),
        (View(0.0, 90.0, 40.0, "above"), (255, 255, 255)),
        (View(0.0, -90.0, 40.0, "below"), (0, 0, 0)),
    ],
)
def test_a_view_sees_the_part_of_the_sphere_it_faces(view: View, expected: tuple[int, ...]) -> None:
    assert centre(render_view(compass_sphere(), view, size=33)) == expected


def test_a_view_is_not_mirrored() -> None:
    seen = render_view(compass_sphere(), View(0.0, 0.0, 60.0, "around"), size=64)
    left, right = seen[32, 8], seen[32, 56]
    assert tuple(left) == (0, 255, 0)  # west of the centre
    assert tuple(right) == (255, 0, 0)


def test_projecting_a_view_and_looking_again_gives_it_back() -> None:
    size = 64
    ramp = np.linspace(0, 255, size, dtype=np.float32)
    across, down = np.meshgrid(ramp, ramp[::-1])
    picture = np.stack([across, down, np.full((size, size), 90.0)], axis=-1).astype(np.float32)
    view = View(30.0, 20.0, 70.0, "around")
    layer, weight = project_view(
        picture, 1440, yaw=view.yaw, pitch=view.pitch, hfov=view.fov, vfov=view.fov
    )
    assert weight.max() == 1.0
    again = render_view(layer, view, size=size)
    inner = slice(4, size - 4)
    assert np.abs(again[inner, inner] - picture[inner, inner]).mean() < 2.0


@pytest.mark.media
def test_the_photo_lands_where_the_real_photo_is_put_back(
    tmp_path: Path, make_image: Callable[..., Path], run_ffmpeg_tool: Callable[..., bytes]
) -> None:
    """compose_sphere pastes the real photo with ffmpeg; the painted surroundings must meet it."""
    photo = make_image(tmp_path / "photo.png", 160, 120)
    width, hfov, pitch = 720, 80.0, -15.0
    chain = photo_projection(160, 120, hfov=hfov, pitch=pitch, sphere_width=width)
    raw = run_ffmpeg_tool(
        "-i", str(photo), "-vf", f"{chain},format=rgba", "-f", "rawvideo", "-"
    )  # fmt: skip
    by_ffmpeg = np.frombuffer(raw, dtype=np.uint8).reshape(width // 2, width, 4)
    pixels = run_ffmpeg_tool("-i", str(photo), "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
    picture = np.frombuffer(pixels, dtype=np.uint8).reshape(120, 160, 3).astype(np.float32)
    layer, weight = project_view(
        picture, width, yaw=0.0, pitch=pitch, hfov=hfov, vfov=photo_vfov(160, 120, hfov)
    )

    ours = weight > 0.5
    theirs = by_ffmpeg[..., 3] > 127
    assert (ours & theirs).sum() / (ours | theirs).sum() > 0.94
    both = ours & theirs
    assert np.abs(layer[both] - by_ffmpeg[..., :3][both]).mean() < 12.0


class FakePainter:
    """Fills the whole view with one colour per call and records what it was shown."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, str]] = []

    def __call__(self, picture: Any, unknown: Any, prompt: str, negative: str, seed: int) -> Any:
        self.calls.append((unknown, prompt))
        number = len(self.calls)
        return np.full(picture.shape, (number * 30, 255 - number * 30, 100), dtype=np.uint8)


def test_complete_sphere_paints_every_direction_and_never_over_the_photo() -> None:
    photo = np.full((120, 160, 3), (200.0, 40.0, 40.0), dtype=np.float32)
    painter = FakePainter()
    sphere = complete_sphere(
        photo, hfov=90.0, pitch=0.0, width=360, context=ROOM, inpaint=painter, seed=7
    )

    assert sphere.shape == (180, 360, 3)
    assert len(painter.calls) == len(VIEWS)
    assert tuple(sphere[90, 180]) == (200, 40, 40)  # the photo's centre stays the photo
    front_unknown = painter.calls[0][0]
    rows, cols = front_unknown.shape
    assert not front_unknown[rows // 2, cols // 2]  # the model is shown the photo as known
    assert front_unknown[2, cols // 2]  # and asked for what lies above it
    back = tuple(int(v) for v in sphere[90, 0])
    assert back in {(120, 135, 100), (150, 105, 100)}  # painted by one of the two back views
    assert tuple(sphere[0, 100]) == (210, 45, 100)  # the zenith by the last, upward view


def test_a_view_plan_with_a_gap_is_refused() -> None:
    photo = np.full((120, 160, 3), 128.0, dtype=np.float32)
    with pytest.raises(MediaError, match="unpainted"):
        complete_sphere(
            photo, hfov=90.0, pitch=0.0, width=360, context=ROOM, inpaint=FakePainter(), seed=7,
            views=VIEWS[:3],
        )  # fmt: skip


def test_up_and_down_are_described_for_rooms_and_for_the_open_air() -> None:
    up, down = View(0.0, 90.0, 120.0, "above"), View(0.0, -90.0, 120.0, "below")
    assert "ceiling" in view_prompt(ROOM, up)
    assert "sky" in view_prompt(GARDEN, up)
    assert "floor" in view_prompt(ROOM, down)
    assert "ground" in view_prompt(GARDEN, down)
    long_room = SceneContext(title="Main bedroom", outdoor=False, surroundings="word " * 200)
    assert len(view_prompt(long_room, VIEWS[0]).split()) < 70  # CLIP reads 77 tokens


def test_each_view_is_prompted_with_its_own_direction() -> None:
    room = SceneContext(
        title="Main bedroom",
        outdoor=False,
        directions=Directions(
            left="white wardrobe",
            right="glass door to the balcony",
            behind="ensuite bathroom door",
            below="oak floor",
            above="white ceiling",
        ),
    )
    prompts = {view.facing: view_prompt(room, view) for view in VIEWS}

    assert "glass door" in prompts["right"] and "wardrobe" not in prompts["right"]
    assert "wardrobe" in prompts["left"] and "glass door" not in prompts["left"]
    assert "ensuite" in prompts["behind"]
    assert "oak floor" in prompts["below"] and "white ceiling" not in prompts["below"]
    assert "white ceiling" in prompts["above"] and "oak floor" not in prompts["above"]
    # Only the front view, where the photo shows the room, names it: on the others the model
    # painted the bed a second time.
    assert [facing for facing, prompt in prompts.items() if "bedroom" in prompt] == ["front"]


def test_views_cover_the_whole_sphere() -> None:
    covered = np.zeros((90, 180), dtype=np.float32)
    for view in VIEWS:
        _, weight = project_view(
            np.zeros((8, 8, 3), dtype=np.float32), 180, yaw=view.yaw, pitch=view.pitch,
            hfov=view.fov, vfov=view.fov,
        )  # fmt: skip
        covered = np.maximum(covered, weight)
    assert covered.min() == 1.0


def test_unknown_pixels_start_from_the_colours_around_them() -> None:
    """Sky above, grass below: the model's starting picture continues them outward instead of
    surrounding the known part with grey (it then painted the photo as a window in a room)."""
    sky, grass = (90.0, 140.0, 230.0), (60.0, 160.0, 60.0)
    picture = np.zeros((50, 70, 3), dtype=np.float32)  # not a power of two on either side
    picture[:25], picture[25:] = sky, grass
    known = np.zeros((50, 70), dtype=bool)
    known[15:35, 25:45] = True

    filled = _fill(np.where(known[..., None], picture, 0.0), known)

    assert np.array_equal(filled[known], picture[known])
    assert np.abs(filled[1, 1] - sky).max() < 1 and np.abs(filled[1, 68] - sky).max() < 1
    assert np.abs(filled[48, 1] - grass).max() < 1 and np.abs(filled[48, 68] - grass).max() < 1


def painter(tmp_path: Path, serve: Serve) -> tuple[DiffusersInpainter, Path]:
    """An inpainter whose model processes run ``serve``; the log counts how many started."""
    log = tmp_path / "processes.log"
    return DiffusersInpainter(str(log), "vae", steps=1, serve=serve), log


def started(log: Path) -> int:
    return len(log.read_text().splitlines())


VIEW = (np.zeros((8, 8, 3), dtype=np.uint8), np.ones((8, 8), dtype=bool), "prompt", "neg", 7)


def test_a_model_process_out_of_memory_is_replaced_and_the_view_painted_again(
    tmp_path: Path,
) -> None:
    paint, log = painter(tmp_path, model_processes.out_of_memory_once)
    try:
        first, second = paint(*VIEW), paint(*VIEW)
    finally:
        paint.close()

    assert int(first[0, 0, 0]) == 7 and int(second[0, 0, 0]) == 7
    assert started(log) == 2  # the replacement went on painting the next view too


def test_a_model_process_that_ends_without_an_answer_is_replaced(tmp_path: Path) -> None:
    paint, log = painter(tmp_path, model_processes.dies_once)
    try:
        painted = paint(*VIEW)
    finally:
        paint.close()

    assert int(painted[0, 0, 0]) == 7 and started(log) == 2


def test_out_of_memory_every_time_stops_the_run_with_what_to_do(tmp_path: Path) -> None:
    paint, log = painter(tmp_path, model_processes.always_out_of_memory)
    with pytest.raises(MediaError, match="close other programs that use it"):
        paint(*VIEW)
    assert started(log) == OOM_ATTEMPTS


def test_any_other_failure_stops_the_run_at_once_with_its_reason(tmp_path: Path) -> None:
    paint, log = painter(tmp_path, model_processes.fails)
    with pytest.raises(MediaError, match="the model's files are damaged"):
        paint(*VIEW)
    assert started(log) == 1
