"""Reprojection geometry: what part of the sphere a photo covers and how it is cut out."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import pytest

from staylens.errors import MediaError
from staylens.media.ffmpeg import probe_image, run_ffmpeg
from staylens.tour.reproject import (
    FIT_MARGIN_PX,
    FlatGeometry,
    flat_geometry,
    horizontal_fov,
    pano_geometry,
    render_flat,
)

PHOTOS = [
    (2400, 1600, 90.0),
    (2048, 1366, 90.0),
    (1280, 900, 75.0),
    (1600, 2400, 67.4),
    (3000, 1000, 110.0),
    (1000, 1000, 60.0),
    (2400, 1600, 140.0),
    (800, 600, 40.0),
]


def geometry(width: int, height: int, hfov: float, **limits: int) -> FlatGeometry:
    return flat_geometry(
        width,
        height,
        hfov,
        long_edge=limits.get("long_edge", 2400),
        max_sphere_width=limits.get("max_sphere_width", 16384),
    )


def photo_point(geo: FlatGeometry, yaw: float, pitch: float) -> tuple[float, float]:
    """Photo pixel (from its centre, y upwards) that looks in the direction yaw/pitch."""
    focal = geo.source_width / 2 / math.tan(math.radians(geo.hfov) / 2)
    x = focal * math.tan(math.radians(yaw))
    y = focal * math.tan(math.radians(pitch)) / math.cos(math.radians(yaw))
    return x, y


def edge_angles(geo: FlatGeometry) -> tuple[float, float]:
    """Yaw and pitch of the outer edge of the cropped rectangle, from the pano data."""
    pano = geo.pano
    yaw = (pano.cropped_x + pano.cropped_width - pano.full_width / 2) / pano.full_width * 360
    pitch = (pano.full_height / 2 - pano.cropped_y) / pano.full_height * 180
    return yaw, pitch


@pytest.mark.parametrize(("width", "height", "hfov"), PHOTOS)
def test_ranges_are_symmetric_and_inside_the_field_of_view(
    width: int, height: int, hfov: float
) -> None:
    geo = geometry(width, height, hfov)
    assert geo.yaw_range[0] == -geo.yaw_range[1]
    assert geo.pitch_range[0] == -geo.pitch_range[1]
    assert 0 < geo.yaw_range[1] < hfov / 2
    assert 0 < geo.pitch_range[1] < geo.vfov / 2
    # the ranges never promise more than the image holds
    yaw_edge, pitch_edge = edge_angles(geo)
    assert geo.yaw_range[1] <= yaw_edge
    assert geo.pitch_range[1] <= pitch_edge
    assert yaw_edge - geo.yaw_range[1] < 0.002
    assert pitch_edge - geo.pitch_range[1] < 0.002


@pytest.mark.parametrize(("width", "height", "hfov"), PHOTOS)
def test_cropped_rectangle_is_centred_inside_the_full_sphere(
    width: int, height: int, hfov: float
) -> None:
    pano = geometry(width, height, hfov).pano
    assert pano.full_width == 2 * pano.full_height
    assert pano.full_width % 4 == 0
    assert pano.cropped_x >= pano.full_width // 4  # inside the front half sphere
    assert pano.cropped_x + pano.cropped_width <= 3 * pano.full_width // 4
    assert pano.cropped_y >= 0
    assert pano.cropped_y + pano.cropped_height <= pano.full_height
    assert 2 * pano.cropped_x + pano.cropped_width == pano.full_width
    assert 2 * pano.cropped_y + pano.cropped_height == pano.full_height


@pytest.mark.parametrize(("width", "height", "hfov"), PHOTOS)
def test_every_pixel_of_the_rectangle_looks_into_the_photo(
    width: int, height: int, hfov: float
) -> None:
    geo = geometry(width, height, hfov)
    yaw_edge, pitch_edge = edge_angles(geo)
    # one sphere pixel in photo pixels is at most 1 / cos^2 at the edge of the picture
    slack = 1.0
    for step in range(0, 21):
        share = step / 20
        for yaw, pitch in ((yaw_edge, pitch_edge * share), (yaw_edge * share, pitch_edge)):
            x, y = photo_point(geo, yaw, pitch)
            assert abs(x) <= geo.source_width / 2 - slack
            assert abs(y) <= geo.source_height / 2 - slack


def test_the_corner_is_what_limits_the_height_of_an_ordinary_photo() -> None:
    geo = geometry(2400, 1600, 90.0)
    yaw_edge, pitch_edge = edge_angles(geo)
    # full width of the photo ...
    assert geo.yaw_range[1] > 44.5
    # ... and the rectangle's corner sits a couple of sphere pixels inside the photo's corner
    x, y = photo_point(geo, yaw_edge, pitch_edge)
    assert geo.source_height / 2 - 3 * FIT_MARGIN_PX * 2 < y < geo.source_height / 2
    assert geo.source_width / 2 - 3 * FIT_MARGIN_PX * 2 < x < geo.source_width / 2
    # at the centre column the photo reaches higher than the rectangle: the barrel is trimmed
    assert geo.pitch_range[1] < geo.vfov / 2 - 5


def test_a_larger_field_of_view_gives_a_wider_yaw_range() -> None:
    ranges = [geometry(2400, 1600, hfov).yaw_range[1] for hfov in (40, 60, 75, 90, 105)]
    assert ranges == sorted(ranges)
    assert ranges[-1] - ranges[0] > 25
    assert ranges[3] == pytest.approx(44.83, abs=0.05)


def test_an_ultra_wide_photo_trades_width_for_height() -> None:
    geo = geometry(2400, 1600, 140.0)
    assert geo.yaw_range[1] < 65  # not the full 70 degrees
    full_width_height = math.degrees(
        math.atan(math.tan(math.radians(geo.vfov) / 2) * math.cos(math.radians(70)))
    )
    assert geo.yaw_range[1] * geo.pitch_range[1] > 70 * full_width_height


def test_portrait_photo_is_taller_than_wide_on_the_sphere() -> None:
    geo = geometry(1600, 2400, horizontal_fov(1600, 2400, 90.0))
    assert geo.vfov == pytest.approx(90.0, abs=1e-6)
    assert geo.pitch_range[1] > geo.yaw_range[1]
    assert geo.pano.cropped_height > geo.pano.cropped_width
    assert geo.yaw_range[1] == pytest.approx(33.6, abs=0.1)


def test_default_field_of_view_belongs_to_the_longer_edge() -> None:
    assert horizontal_fov(2400, 1600, 90.0) == 90.0
    assert horizontal_fov(1000, 1000, 80.0) == 80.0
    assert horizontal_fov(1600, 2400, 90.0) == pytest.approx(67.38, abs=0.01)
    # the same lens turned on its side: the short edge of both orientations agrees
    landscape = geometry(2400, 1600, 90.0)
    assert horizontal_fov(1600, 2400, 90.0) == pytest.approx(landscape.vfov, abs=1e-9)
    with pytest.raises(MediaError):
        horizontal_fov(0, 100, 90.0)


def test_full_sphere_keeps_the_resolution_of_the_centre_of_the_photo() -> None:
    geo = geometry(2400, 1600, 90.0)
    focal = 1200 / math.tan(math.radians(45))
    assert geo.pano.full_width == pytest.approx(2 * math.pi * focal, abs=2)
    sphere_px_per_degree = geo.pano.full_width / 360
    photo_px_per_degree = focal * math.tan(math.radians(1))
    assert sphere_px_per_degree == pytest.approx(photo_px_per_degree, rel=0.001)


def test_photo_is_limited_to_the_long_edge_first() -> None:
    big = geometry(6000, 4000, 90.0)
    assert (big.source_width, big.source_height) == (2400, 1600)
    assert big == geometry(2400, 1600, 90.0)
    tall = geometry(3000, 6000, 60.0)
    assert (tall.source_width, tall.source_height) == (1200, 2400)
    small = geometry(1280, 900, 90.0)
    assert (small.source_width, small.source_height) == (1280, 900)


def test_sphere_width_cap_shrinks_the_photo_but_not_the_angles() -> None:
    free = geometry(2400, 1600, 50.0)
    capped = geometry(2400, 1600, 50.0, max_sphere_width=8192)
    assert free.pano.full_width > 8192
    assert capped.pano.full_width == 8192
    assert capped.source_width < 2400
    assert capped.source_width / capped.source_height == pytest.approx(1.5, abs=0.002)
    # the two-pixel safety margin is a larger angle on the smaller sphere
    assert capped.yaw_range[1] == pytest.approx(free.yaw_range[1], abs=0.1)
    assert capped.pitch_range[1] == pytest.approx(free.pitch_range[1], abs=0.1)
    assert capped.yaw_range[1] < free.yaw_range[1]


@pytest.mark.parametrize(
    ("width", "height", "hfov"),
    [(0, 100, 90.0), (100, -1, 90.0), (2400, 1600, 5.0), (2400, 1600, 175.0), (6, 4, 90.0)],
)
def test_unusable_photos_are_refused(width: int, height: int, hfov: float) -> None:
    with pytest.raises(MediaError):
        geometry(width, height, hfov)


def test_panorama_covers_the_whole_sphere() -> None:
    geo = pano_geometry(4096, 2048, max_width=6144)
    assert (geo.width, geo.height) == (4096, 2048)
    pano = geo.pano
    assert (pano.full_width, pano.full_height) == (4096, 2048)
    assert (pano.cropped_width, pano.cropped_height) == (4096, 2048)
    assert (pano.cropped_x, pano.cropped_y) == (0, 0)


def test_panorama_is_scaled_down_to_the_maximum_width() -> None:
    geo = pano_geometry(12000, 6000, max_width=6144)
    assert (geo.width, geo.height) == (6144, 3072)
    assert geo.pano.full_width == geo.pano.cropped_width == 6144
    odd = pano_geometry(5001, 2500, max_width=6144)
    assert (odd.width, odd.height) == (5000, 2500)


@pytest.mark.parametrize(("width", "height"), [(4000, 3000), (2048, 2048), (4096, 2000), (0, 0)])
def test_panorama_must_be_two_to_one(width: int, height: int) -> None:
    with pytest.raises(MediaError):
        pano_geometry(width, height, max_width=6144)


def gray_pixels(path: Path) -> bytes:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True,
        check=True,
    )
    return proc.stdout


@pytest.mark.media
def test_rendered_photo_has_the_announced_size_and_no_empty_pixels(tmp_path: Path) -> None:
    run_ffmpeg(
        "ffmpeg",
        ["-f", "lavfi", "-i", "color=c=white:s=1200x800", "-frames:v", "1", "white.png"],
        cwd=tmp_path,
    )
    for hfov in (60.0, 90.0, 130.0):
        geo = geometry(1200, 800, hfov)
        render_flat("ffmpeg", geo, "white.png", "out.jpg", cwd=tmp_path, quality=2)
        info = probe_image("ffprobe", tmp_path / "out.jpg")
        assert (info.width, info.height) == (geo.pano.cropped_width, geo.pano.cropped_height)
        # outside the photo v360 paints black; a white photo must come out white everywhere
        assert min(gray_pixels(tmp_path / "out.jpg")) >= 250


@pytest.mark.media
def test_rendered_photo_puts_a_detail_where_the_geometry_says(tmp_path: Path) -> None:
    # a black square centred 400 px right of and 250 px above the centre of a 1200 x 800 photo
    box = "drawbox=x=990:y=140:w=20:h=20:color=black:t=fill"
    source = ["-f", "lavfi", "-i", "color=c=white:s=1200x800", "-vf", box]
    run_ffmpeg("ffmpeg", [*source, "-frames:v", "1", "dot.png"], cwd=tmp_path)
    geo = geometry(1200, 800, 90.0)
    render_flat("ffmpeg", geo, "dot.png", "out.jpg", cwd=tmp_path, quality=2)
    pixels = gray_pixels(tmp_path / "out.jpg")
    width, height = geo.pano.cropped_width, geo.pano.cropped_height
    dark = [divmod(i, width) for i, value in enumerate(pixels) if value < 80]
    assert dark
    row = sum(y for y, _ in dark) / len(dark) + 0.5
    column = sum(x for _, x in dark) / len(dark) + 0.5
    focal = 600.0
    yaw = math.degrees(math.atan(400 / focal))
    pitch = math.degrees(math.atan(250 / focal * math.cos(math.radians(yaw))))
    per_degree = geo.pano.full_width / 360
    assert column == pytest.approx(width / 2 + yaw * per_degree, abs=1.5)
    assert row == pytest.approx(height / 2 - pitch * per_degree, abs=1.5)
