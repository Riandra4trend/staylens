"""Camera paths must never show anything outside the photo, and must move as far as it allows."""

from __future__ import annotations

import itertools
import math
from typing import get_args

import pytest

from staylens.schemas.media import Motion
from staylens.video.lookaround import (
    SAFETY_MARGIN,
    CameraPath,
    CameraPose,
    photo_fov,
    plan_camera_path,
    view_corners,
    view_half_extents,
    view_inside,
)

MOTIONS: tuple[Motion, ...] = get_args(Motion)
PHOTOS = {
    "3:2 landscape": (2048, 1365),
    "16:9 landscape": (1920, 1080),
    "4:3 landscape": (1600, 1200),
    "square": (1500, 1500),
    "2:3 portrait": (1365, 2048),
    "9:16 portrait": (1080, 1920),
    "panorama strip": (3000, 1000),
}
OUTPUTS = {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080)}


def plan(
    photo: tuple[int, int],
    output: tuple[int, int],
    motion: Motion,
    *,
    assumed_hfov: float = 90.0,
    view_hfov: float = 62.0,
) -> CameraPath:
    return plan_camera_path(*photo, *output, motion, assumed_hfov=assumed_hfov, view_hfov=view_hfov)


def sweep(path: CameraPath) -> float:
    return abs(path.end.yaw - path.start.yaw) + abs(path.end.pitch - path.start.pitch)


@pytest.mark.parametrize("photo", PHOTOS.values(), ids=PHOTOS.keys())
@pytest.mark.parametrize("output", OUTPUTS.values(), ids=OUTPUTS.keys())
@pytest.mark.parametrize("motion", MOTIONS)
@pytest.mark.parametrize("assumed_hfov", [60.0, 90.0, 110.0])
def test_every_frame_stays_inside_the_photo(
    photo: tuple[int, int], output: tuple[int, int], motion: Motion, assumed_hfov: float
) -> None:
    path = plan(photo, output, motion, assumed_hfov=assumed_hfov)
    limit = 1.0 - SAFETY_MARGIN + 1e-9
    for step in range(101):
        pose = path.pose_at(step / 100)
        for u, v in view_corners(pose, path.photo_h_fov, path.photo_v_fov):
            assert abs(u) <= limit and abs(v) <= limit, (step, pose, u, v)
        assert view_inside(pose, path.photo_h_fov, path.photo_v_fov)


@pytest.mark.parametrize("photo", PHOTOS.values(), ids=PHOTOS.keys())
@pytest.mark.parametrize("output", OUTPUTS.values(), ids=OUTPUTS.keys())
@pytest.mark.parametrize("motion", MOTIONS)
def test_the_camera_always_moves_and_keeps_the_output_shape(
    photo: tuple[int, int], output: tuple[int, int], motion: Motion
) -> None:
    path = plan(photo, output, motion)
    assert path.start != path.end
    for pose in (path.start, path.pose_at(0.5), path.end):
        shape = math.tan(math.radians(pose.h_fov) / 2) / math.tan(math.radians(pose.v_fov) / 2)
        assert shape == pytest.approx(output[0] / output[1], rel=1e-6)


def test_motion_directions() -> None:
    photo, output = (2048, 1365), (1920, 1080)
    right, left = plan(photo, output, "pan_right"), plan(photo, output, "pan_left")
    assert right.start.yaw < 0 < right.end.yaw
    assert (left.start.yaw, left.end.yaw) == (right.end.yaw, right.start.yaw)
    assert right.start.pitch == right.end.pitch == 0.0

    tall = (1365, 2048)
    up, down = plan(tall, output, "tilt_up"), plan(tall, output, "tilt_down")
    assert up.start.pitch < 0 < up.end.pitch
    assert (down.start.pitch, down.end.pitch) == (up.end.pitch, up.start.pitch)

    push, pull = plan(photo, output, "push_in"), plan(photo, output, "pull_out")
    assert push.end.h_fov < push.start.h_fov
    assert (pull.start.h_fov, pull.end.h_fov) == (push.end.h_fov, push.start.h_fov)
    assert push.start.yaw == push.end.yaw == push.start.pitch == push.end.pitch == 0.0


def test_pan_right_looks_at_the_left_of_the_photo_first() -> None:
    path = plan((2048, 1365), (1920, 1080), "pan_right")
    start = [u for u, _ in view_corners(path.start, path.photo_h_fov, path.photo_v_fov)]
    end = [u for u, _ in view_corners(path.end, path.photo_h_fov, path.photo_v_fov)]
    assert sum(start) < 0 < sum(end)


def test_tilt_up_looks_at_the_bottom_of_the_photo_first() -> None:
    path = plan((1365, 2048), (1920, 1080), "tilt_up")
    start = [v for _, v in view_corners(path.start, path.photo_h_fov, path.photo_v_fov)]
    end = [v for _, v in view_corners(path.end, path.photo_h_fov, path.photo_v_fov)]
    assert sum(start) > 0 > sum(end)  # image y grows downwards


def test_a_larger_assumed_fov_gives_more_rotation() -> None:
    sweeps = [
        sweep(plan((2048, 1365), (1920, 1080), "pan_right", assumed_hfov=fov))
        for fov in (70.0, 80.0, 90.0, 100.0)
    ]
    assert sweeps == sorted(sweeps)
    assert sweeps[-1] > sweeps[0] + 3.0


def test_a_standard_listing_photo_gets_a_visible_look_around() -> None:
    path = plan((2048, 1365), (1920, 1080), "pan_right")
    assert path.motion == "pan_right" and not path.degraded
    assert 15.0 <= sweep(path) <= 30.0
    assert path.start.h_fov >= 50.0  # the window was not narrowed to a keyhole to get there


def test_portrait_output_from_a_landscape_photo_uses_a_narrower_view() -> None:
    wide = plan((2048, 1365), (1920, 1080), "pan_right")
    tall = plan((2048, 1365), (1080, 1920), "pan_right")
    assert tall.start.h_fov < wide.start.h_fov
    assert tall.start.v_fov < tall.photo_v_fov
    assert tall.motion == "pan_right"
    # the sweep is capped relative to the window, so a narrower window turns through fewer
    # degrees while the picture still travels as far across the frame
    assert 10.0 < sweep(tall) < sweep(wide)
    assert sweep(tall) / tall.start.h_fov == pytest.approx(sweep(wide) / wide.start.h_fov, rel=0.1)


def test_portrait_photo_is_the_same_lens_turned_on_its_side() -> None:
    assert photo_fov(1365, 2048, 90.0) == pytest.approx(photo_fov(2048, 1365, 90.0)[::-1])
    h_fov, v_fov = photo_fov(3000, 2000, 90.0)
    assert h_fov == 90.0
    assert v_fov == pytest.approx(67.38, abs=0.01)


def test_view_fov_is_quoted_for_16_9_and_keeps_its_diagonal_in_other_shapes() -> None:
    wide_x, wide_y = view_half_extents(1920, 1080, 62.0)
    assert math.degrees(2 * math.atan(wide_x)) == pytest.approx(62.0)
    tall_x, tall_y = view_half_extents(1080, 1920, 62.0)
    assert (tall_x, tall_y) == pytest.approx((wide_y, wide_x))
    square_x, square_y = view_half_extents(1080, 1080, 62.0)
    assert square_x == pytest.approx(square_y)
    assert math.hypot(square_x, square_y) == pytest.approx(math.hypot(wide_x, wide_y))


NARROW = (900, 2400)  # an upright strip: far narrower than a 16:9 window even when zoomed


@pytest.mark.parametrize("motion", ["pan_right", "pan_left"])
def test_a_photo_too_narrow_to_pan_degrades_to_a_gentle_push_in(motion: Motion) -> None:
    path = plan(NARROW, (1920, 1080), motion)
    assert path.requested == motion
    assert path.motion == "push_in" and path.degraded
    assert path.start.yaw == path.end.yaw == 0.0
    assert path.end.h_fov < path.start.h_fov
    requested_push = plan(NARROW, (1920, 1080), "push_in")
    assert path.start.h_fov / path.end.h_fov < requested_push.start.h_fov / requested_push.end.h_fov


def test_a_tight_photo_narrows_the_view_to_keep_a_visible_pan() -> None:
    roomy = plan((2048, 1365), (1920, 1080), "pan_right")
    tight = plan((1080, 1920), (1920, 1080), "pan_right")  # 9:16 photo, 16:9 output
    assert tight.motion == "pan_right"
    assert roomy.start.h_fov == pytest.approx(62.0)
    assert (
        0.75 * 0.999
        <= math.tan(math.radians(tight.start.h_fov) / 2) / math.tan(math.radians(31.0))
        < 1.0
    )
    assert sweep(tight) / tight.start.h_fov >= 0.12


@pytest.mark.parametrize("motion", ["tilt_up", "tilt_down"])
def test_a_photo_too_flat_to_tilt_degrades_to_a_gentle_push_in(motion: Motion) -> None:
    path = plan((3000, 1000), (1080, 1920), motion)
    assert path.motion == "push_in" and path.degraded


def test_a_small_assumed_fov_leaves_no_room_and_degrades() -> None:
    path = plan((1920, 1080), (1920, 1080), "pan_right", assumed_hfov=40.0, view_hfov=62.0)
    assert path.motion == "push_in"
    assert path.start.h_fov < 40.0


def test_push_zooms_at_constant_speed() -> None:
    path = plan((2048, 1365), (1920, 1080), "push_in")
    scale = [math.tan(math.radians(path.pose_at(t).h_fov) / 2) for t in (0.0, 0.25, 0.5, 0.75, 1.0)]
    ratios = [later / earlier for earlier, later in itertools.pairwise(scale)]
    assert ratios == pytest.approx([ratios[0]] * 4)
    assert ratios[0] < 1.0


def test_view_inside_reports_a_camera_turned_past_the_edge() -> None:
    photo_h, photo_v = photo_fov(2048, 1365, 90.0)
    ahead = CameraPose(yaw=0.0, pitch=0.0, h_fov=62.0, v_fov=37.35)
    assert view_inside(ahead, photo_h, photo_v)
    assert view_inside(CameraPose(10.0, 0.0, 62.0, 37.35), photo_h, photo_v)
    assert not view_inside(CameraPose(20.0, 0.0, 62.0, 37.35), photo_h, photo_v)
    assert not view_inside(CameraPose(0.0, 20.0, 62.0, 37.35), photo_h, photo_v)
    assert not view_inside(CameraPose(80.0, 0.0, 62.0, 37.35), photo_h, photo_v)


def test_corners_of_a_centred_view_match_the_fov_ratio() -> None:
    corners = view_corners(CameraPose(0.0, 0.0, 45.0, 30.0), 90.0, 60.0)
    expected_u = math.tan(math.radians(22.5)) / math.tan(math.radians(45.0))
    expected_v = math.tan(math.radians(15.0)) / math.tan(math.radians(30.0))
    u, v = expected_u, expected_v
    flat = [value for corner in corners for value in corner]
    assert flat == pytest.approx([-u, -v, u, -v, u, v, -u, v])  # clockwise from the top left


def test_invalid_sizes_are_rejected() -> None:
    with pytest.raises(ValueError, match="photo size"):
        plan((0, 100), (1920, 1080), "pan_right")
    with pytest.raises(ValueError, match="output size"):
        plan((2000, 1000), (0, 1080), "pan_right")
