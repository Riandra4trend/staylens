"""Shared helpers for the sphere tests: synthetic pictures made with ffmpeg's lavfi sources and
plain-Python pixel reads (no imaging library is installed)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from staylens.media.ffmpeg import probe_image, resolve_tool


def ffmpeg(*args: str) -> bytes:
    """Run ffmpeg quietly and return its stdout; fails the test when ffmpeg fails."""
    proc = subprocess.run(
        [resolve_tool("ffmpeg"), "-y", "-v", "error", "-nostdin", *args],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")[-600:]
    return proc.stdout


@dataclass(frozen=True)
class Rgb:
    """One picture as rgb24."""

    width: int
    height: int
    data: bytes

    def at(self, x: int, y: int) -> tuple[int, int, int]:
        offset = (y * self.width + x) * 3
        r, g, b = self.data[offset : offset + 3]
        return r, g, b


def near(pixel: tuple[int, int, int], expected: tuple[int, int, int], tolerance: int) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(pixel, expected, strict=True))


# Test modules cannot import this file under --import-mode=importlib, so the helpers travel
# as fixtures.


@pytest.fixture
def run_ffmpeg_tool() -> Callable[..., bytes]:
    return ffmpeg


@pytest.fixture
def make_image() -> Callable[..., Path]:
    """``make_image(path, width, height, source="testsrc2")``: one synthetic picture; the file
    extension picks the format."""

    def make(path: Path, width: int, height: int, source: str = "testsrc2") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        separator = ":" if "=" in source else "="
        ffmpeg(
            "-f", "lavfi", "-i", f"{source}{separator}s={width}x{height}", "-frames:v", "1",
            "-update", "1", str(path),
        )  # fmt: skip
        return path

    return make


@pytest.fixture
def rgb_pixels() -> Callable[[Path], Rgb]:
    def pixels(path: Path) -> Rgb:
        info = probe_image("ffprobe", path)
        data = ffmpeg("-i", str(path), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
        assert len(data) == info.width * info.height * 3, f"{path.name}: unexpected size"
        return Rgb(info.width, info.height, data)

    return pixels


@pytest.fixture
def near_colour() -> Callable[[tuple[int, int, int], tuple[int, int, int], int], bool]:
    return near
