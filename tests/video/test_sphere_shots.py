"""Shots filmed inside a 360 sphere: where the camera starts, which way and how far it turns,
how the shot is cached, and one real render next to a flat shot."""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

import pytest

from staylens.config import load_config
from staylens.schemas.media import LocalPanorama, LocalPhoto, Motion, Shot, Storyboard
from staylens.storage.io import sha256_file
from staylens.video import render
from staylens.video.lookaround import (
    CameraPath,
    plan_camera_path,
    plan_sphere_path,
    sphere_turn,
    view_half_extents,
)

MOTIONS: tuple[Motion, ...] = get_args(Motion)
RIGHT: tuple[Motion, ...] = ("pan_right", "push_in", "tilt_up")


def sphere_path(
    motion: Motion,
    *,
    yaw: float = 0.0,
    pitch: float = 0.0,
    sweep: float = 100.0,
    output: tuple[int, int] = (1920, 1080),
) -> CameraPath:
    return plan_sphere_path(
        *output, motion, photo_yaw=yaw, photo_pitch=pitch, view_hfov=62.0, sweep_deg=sweep
    )


@pytest.mark.parametrize("motion", MOTIONS)
@pytest.mark.parametrize(("yaw", "pitch"), [(0.0, 0.0), (-35.0, 8.0), (170.0, -12.0)])
def test_the_camera_starts_centred_on_the_photo(motion: Motion, yaw: float, pitch: float) -> None:
    path = sphere_path(motion, yaw=yaw, pitch=pitch)
    assert (path.start.yaw, path.start.pitch) == (yaw, pitch)
    assert path.end.pitch == pitch  # the turn is horizontal only
    assert (path.photo_h_fov, path.photo_v_fov) == (360.0, 180.0)


@pytest.mark.parametrize("motion", MOTIONS)
def test_the_motion_picks_the_direction_of_the_turn(motion: Motion) -> None:
    path = sphere_path(motion, yaw=20.0)
    expected = 1 if motion in RIGHT else -1
    assert sphere_turn(motion) == expected
    assert path.end.yaw - path.start.yaw == pytest.approx(expected * 100.0)
    assert path.motion == ("pan_right" if expected > 0 else "pan_left")
    assert path.requested == motion


@pytest.mark.parametrize("sweep", [20.0, 100.0, 240.0, 360.0])
def test_the_sweep_comes_from_the_setting(sweep: float) -> None:
    assert sphere_path("pan_left", sweep=sweep).end.yaw == pytest.approx(-sweep)
    assert sphere_path("pan_right", sweep=sweep).end.yaw == pytest.approx(sweep)


def test_the_window_is_the_nominal_one_for_the_output_shape() -> None:
    for output in ((1920, 1080), (1080, 1920), (1080, 1080)):
        path = sphere_path("pan_right", output=output)
        tx, ty = view_half_extents(*output, 62.0)
        assert path.start.h_fov == pytest.approx(math.degrees(2 * math.atan(tx)))
        assert path.start.v_fov == pytest.approx(math.degrees(2 * math.atan(ty)))
        assert (path.end.h_fov, path.end.v_fov) == (path.start.h_fov, path.start.v_fov)
    assert sphere_path("pan_right").start.h_fov == pytest.approx(62.0)
    # a portrait frame keeps the same lens: 62 degrees tall rather than 62 wide
    assert sphere_path("pan_right", output=(1080, 1920)).start.v_fov == pytest.approx(62.0)


def test_a_turn_past_the_back_of_the_sphere_is_folded_into_range() -> None:
    commands = render._camera_commands(sphere_path("pan_right", yaw=150.0), 4.0)
    assert (
        commands == "0.0-4.000000 [expr] v360 yaw 'mod(lerp(150.00000,250.00000,TI)+180,360)-180';"
    )
    assert render._wrapped_yaw(250.0) == pytest.approx(-110.0)
    assert render._wrapped_yaw(-180.0) == -180.0
    assert render._wrapped_yaw(45.0) == 45.0
    inside = render._camera_commands(sphere_path("pan_left", yaw=60.0), 2.0)
    assert inside == "0.0-2.000000 [expr] v360 yaw 'lerp(60.00000,-40.00000,TI)';"


def test_a_dense_sphere_is_shrunk_before_sampling_and_a_sparse_one_is_not() -> None:
    path = sphere_path("pan_right", output=(1920, 1080))
    sparse = render._Source("pano/1.jpg", 4096, 2048, sphere=True)
    assert render._prescale(sparse, path, 1920) is None
    small = sphere_path("pan_right", output=(320, 180))
    shrunk = render._prescale(sparse, small, 320)
    assert shrunk is not None
    width, height = shrunk
    assert 2000 < width < 2200 and height == width // 2  # 1.25 * pi * 320 / tan(31 deg)


def test_the_shot_key_tells_spheres_from_photos_and_follows_the_sphere_bytes(
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "a.jpg", tmp_path / "b.jpg"
    first.write_bytes(b"sphere one")
    second.write_bytes(b"sphere two")
    path = sphere_path("pan_right")
    flat = plan_camera_path(2048, 1365, 1920, 1080, "pan_right", assumed_hfov=90, view_hfov=62)

    def key(file: Path, camera: CameraPath, turn: tuple[float, int] | None) -> str:
        return render._shot_key(sha256_file(file), camera, (1920, 1080), 30, 90, turn=turn)

    sphere_key = key(first, path, (100.0, 1))
    assert key(first, path, (100.0, 1)) == sphere_key
    assert key(second, path, (100.0, 1)) != sphere_key  # a regenerated sphere renders again
    assert key(first, path, (120.0, 1)) != sphere_key
    assert key(first, path, (100.0, -1)) != sphere_key
    assert key(first, path, None) != sphere_key  # same bytes as a flat source
    assert key(first, flat, None) != key(first, flat, (100.0, 1))


@pytest.mark.media
def test_a_sphere_shot_renders_and_turns_next_to_a_flat_shot(
    tmp_path: Path,
    make_image: Callable[..., Path],
    video_frame: Callable[..., Any],
) -> None:
    make_image(tmp_path / "photos" / "00.jpg", 900, 600, "testsrc2")
    make_image(tmp_path / "photos" / "01.jpg", 960, 540, "smptebars")
    make_image(tmp_path / "pano" / "01.jpg", 720, 360, "testsrc")
    photos = [
        LocalPhoto(
            index=index,
            path=f"photos/{index:02d}.jpg",
            url=f"https://img.example/{index}",
            width=width,
            height=height,
        )
        for index, (width, height) in enumerate([(900, 600), (960, 540)])
    ]
    sphere = LocalPanorama(
        photo=1,
        path="pano/01.jpg",
        width=720,
        height=360,
        photo_hfov=90.0,
        photo_vfov=56.0,
        photo_yaw=120.0,  # the 100 degree turn crosses the back of the sphere
        model="@cf/test",
        prompt="test",
    )
    story = Storyboard(
        title="Villa Test",
        tagline="Villa in Seminyak",
        closing_line="Seminyak, Bali",
        shots=[
            Shot(photo=0, room="exterior", label="Arrival", motion="pan_right", duration_s=3.0),
            Shot(photo=1, room="living", label="Living room", motion="push_in", duration_s=2.0),
        ],
    )
    sizes = {"16:9": (320, 180), "9:16": (180, 320)}
    cfg = load_config(None, {"video": {"sizes": sizes, "fps": 15}})
    out = render.render_video(
        story, photos, tmp_path, cfg, variant="full", aspect="16:9", panoramas={1: sphere}
    )

    assert out.duration_s == pytest.approx(8.0, abs=0.07)  # 3 s + 2 s + the 3 s end card
    film = tmp_path / out.path
    early = video_frame(film, 3.4)  # the sphere shot, after the crossfade
    late = video_frame(film, 4.6)  # same shot, before the end card fades in
    assert early.diff(late, (0.0, 0.0, 1.0, 0.7)) > 10.0

    shots_dir = tmp_path / "video" / "shots"
    assert len(list(shots_dir.iterdir())) == 2
    # the same photo filmed flat is another clip, and so is a regenerated sphere
    render.render_video(story, photos, tmp_path, cfg, variant="full", aspect="16:9")
    assert len(list(shots_dir.iterdir())) == 3
    make_image(tmp_path / "pano" / "01.jpg", 720, 360, "testsrc2")
    render.render_video(
        story, photos, tmp_path, cfg, variant="full", aspect="16:9", panoramas={1: sphere}
    )
    assert len(list(shots_dir.iterdir())) == 4
