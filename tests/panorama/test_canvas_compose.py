"""The canvas sent to the model and the finished sphere, from synthetic pictures."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from staylens.config import AppConfig, load_config
from staylens.errors import MediaError
from staylens.panorama.canvas import make_canvas, photo_projection, photo_vfov
from staylens.panorama.compose import GAIN_RANGE, colour_match, compose_sphere

PHOTO_COLOUR = "0xC08040"
PHOTO_RGB = (0xC0, 0x80, 0x40)
DARK_COLOUR = "0x906030"  # the photo 48/32/16 levels darker, as a model might return it
GREEN = (0, 255, 0)

Pixels = Callable[[Path], Any]
Near = Callable[[tuple[int, int, int], tuple[int, int, int], int], bool]


def config() -> AppConfig:
    return load_config(None, {"tour": {"jpeg_quality": 2}})


def row(pitch: float, height: int) -> int:
    """Pixel row of an equirectangular picture ``height`` tall that looks at ``pitch``."""
    return round(height / 2 - pitch * height / 180)


def test_vertical_fov_follows_the_aspect_ratio() -> None:
    assert photo_vfov(1000, 1000, 90.0) == pytest.approx(90.0)
    assert photo_vfov(2560, 1708, 90.0) == pytest.approx(67.42, abs=0.01)


def test_projection_scales_a_sharp_photo_down_first() -> None:
    chain = photo_projection(2560, 1708, hfov=90.0, pitch=10.0, sphere_width=512)
    assert chain.startswith("scale=")
    assert "pitch=-10.00000" in chain
    assert "alpha_mask=1" in chain
    assert photo_projection(400, 300, hfov=90.0, pitch=0.0, sphere_width=4096).startswith("v360")


def test_colour_match_maps_mean_and_spread_inside_the_footprint() -> None:
    # sixteen pixels inside the footprint, four outside that must not count
    generated = bytes([10, 20, 30, 30, 40, 50] * 8 + [255, 255, 255] * 4)
    photo = bytes([30, 60, 90, 255, 50, 80, 110, 255] * 8 + [0, 0, 0, 0] * 4)
    correction = colour_match(generated, photo)
    assert [gain for gain, _ in correction] == pytest.approx([1.0, 1.0, 1.0])
    assert [offset for _, offset in correction] == pytest.approx([20.0, 40.0, 60.0])


def test_colour_match_holds_the_gain_in_range() -> None:
    generated = bytes([0, 0, 0, 200, 200, 200] * 20)  # spread 100
    photo = bytes([90, 90, 90, 255, 110, 110, 110, 255] * 20)  # spread 10
    assert [gain for gain, _ in colour_match(generated, photo)] == [GAIN_RANGE[0]] * 3
    flat = bytes([100, 100, 100] * 40)  # no spread: only the offset moves
    assert colour_match(flat, photo) == [(1.0, 0.0)] * 3


def test_colour_match_without_a_footprint_changes_nothing() -> None:
    assert colour_match(bytes(3 * 40), bytes(4 * 40)) == [(1.0, 0.0)] * 3


@pytest.mark.media
def test_canvas_is_green_around_the_photo(
    tmp_path: Path,
    make_image: Callable[..., Path],
    rgb_pixels: Pixels,
    near_colour: Near,
) -> None:
    photo = make_image(tmp_path / "photo.png", 400, 300, f"color=c={PHOTO_COLOUR}")
    canvas = tmp_path / "canvas.png"
    make_canvas(photo, canvas, hfov=90.0, pitch=0.0, cfg=config())
    pixels = rgb_pixels(canvas)
    assert (pixels.width, pixels.height) == (512, 256)
    for x, y in ((0, 0), (511, 0), (0, 255), (511, 255), (0, 128), (400, 128)):
        assert pixels.at(x, y) == GREEN, (x, y)
    assert near_colour(pixels.at(256, 128), PHOTO_RGB, 2)
    # 90 degrees across: a quarter of the sphere's width, centred
    assert near_colour(pixels.at(256 - 60, 128), PHOTO_RGB, 2)
    assert pixels.at(256 - 70, 128) == GREEN
    assert pixels.at(256, row(50, 256)) == GREEN


@pytest.mark.media
def test_canvas_pitch_moves_the_photo_up(
    tmp_path: Path,
    make_image: Callable[..., Path],
    rgb_pixels: Pixels,
    near_colour: Near,
) -> None:
    photo = make_image(tmp_path / "photo.png", 400, 300, f"color=c={PHOTO_COLOUR}")
    canvas = tmp_path / "canvas.png"
    make_canvas(photo, canvas, hfov=90.0, pitch=30.0, cfg=config())
    pixels = rgb_pixels(canvas)
    assert near_colour(pixels.at(256, row(50, 256)), PHOTO_RGB, 2)
    assert pixels.at(256, row(-20, 256)) == GREEN


def _sphere(
    tmp_path: Path,
    run_ffmpeg_tool: Callable[..., bytes],
    photo: Path,
    background: str,
    name: str,
    size: str = "512x256",
) -> Path:
    """A stand-in for the model's answer: ``photo`` projected on a sphere over a plain
    ``background``, as if the model had kept the photo area."""
    width = int(size.split("x")[0])
    chain = photo_projection(400, 300, hfov=90.0, pitch=0.0, sphere_width=width)
    out = tmp_path / name
    run_ffmpeg_tool(
        "-i", str(photo), "-filter_complex",
        f"color=c={background}:s={size}[bg];[0]{chain},scale={size}[p];"
        "[bg][p]overlay=format=auto,format=rgb24",
        "-frames:v", "1", "-update", "1", str(out),
    )  # fmt: skip
    return out


@pytest.mark.media
def test_composed_sphere_shows_the_photo_and_the_generated_surroundings(
    tmp_path: Path,
    make_image: Callable[..., Path],
    run_ffmpeg_tool: Callable[..., bytes],
    rgb_pixels: Pixels,
    near_colour: Near,
) -> None:
    photo = make_image(tmp_path / "photo.png", 400, 300, f"color=c={PHOTO_COLOUR}")
    generated = _sphere(tmp_path, run_ffmpeg_tool, photo, "0x00FF00", "generated.png")
    out = tmp_path / "out" / "sphere.jpg"
    compose_sphere(generated, photo, out, hfov=90.0, pitch=0.0, output_width=1024, cfg=config())
    pixels = rgb_pixels(out)
    assert (pixels.width, pixels.height) == (1024, 512)
    assert near_colour(pixels.at(512, 256), PHOTO_RGB, 6)
    assert near_colour(pixels.at(512 - 100, 256), PHOTO_RGB, 6)  # 35 degrees left
    assert near_colour(pixels.at(0, 256), GREEN, 12)  # behind the camera
    assert near_colour(pixels.at(512, 20), GREEN, 12)  # straight up
    assert not list((tmp_path / "out").glob(".compose-*"))


@pytest.mark.media
def test_colour_match_lifts_a_darker_generated_sphere(
    tmp_path: Path,
    make_image: Callable[..., Path],
    run_ffmpeg_tool: Callable[..., bytes],
    rgb_pixels: Pixels,
    near_colour: Near,
) -> None:
    photo = make_image(tmp_path / "photo.png", 400, 300, f"color=c={PHOTO_COLOUR}")
    dark = make_image(tmp_path / "dark.png", 400, 300, f"color=c={DARK_COLOUR}")
    generated = _sphere(tmp_path, run_ffmpeg_tool, dark, "0x606060", "generated.png")
    out = tmp_path / "sphere.jpg"
    compose_sphere(generated, photo, out, hfov=90.0, pitch=0.0, output_width=1024, cfg=config())
    pixels = rgb_pixels(out)
    assert near_colour(pixels.at(512, 256), PHOTO_RGB, 6)
    # the grey surroundings (96) moved by the photo's lead of 48/32/16 levels
    far = pixels.at(0, 256)
    assert near_colour(far, (144, 128, 112), 8), far
    # right outside the photo's edge the tone continues the photo's
    edge = pixels.at(512 + 140, 256)
    assert near_colour(edge, (144, 128, 112), 10), edge


@pytest.mark.media
def test_generated_image_must_be_two_to_one(
    tmp_path: Path, make_image: Callable[..., Path]
) -> None:
    photo = make_image(tmp_path / "photo.png", 400, 300)
    square = make_image(tmp_path / "square.png", 256, 256)
    with pytest.raises(MediaError, match="not 2:1"):
        compose_sphere(
            square, photo, tmp_path / "x.jpg", hfov=90.0, pitch=0.0, output_width=1024,
            cfg=config(),
        )  # fmt: skip
