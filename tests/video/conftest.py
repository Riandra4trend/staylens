"""Shared helpers for the video tests: synthetic pictures made with ffmpeg's lavfi sources and
plain-Python pixel comparison (no imaging library is installed)."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from staylens.media.ffmpeg import probe_image, probe_video, resolve_tool

MakeImage = Callable[..., Path]


def ffmpeg(*args: str) -> bytes:
    """Run ffmpeg quietly and return its stdout; fails the test when ffmpeg fails."""
    proc = subprocess.run(
        [resolve_tool("ffmpeg"), "-y", "-v", "error", "-nostdin", *args],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")[-600:]
    return proc.stdout


@pytest.fixture
def make_image() -> MakeImage:
    """``make_image(path, width, height, source="testsrc2")`` writes one synthetic picture; the
    file extension picks the format."""

    def make(path: Path, width: int, height: int, source: str = "testsrc2") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        separator = ":" if "=" in source else "="  # "color=c=white" already has options
        ffmpeg(
            "-f", "lavfi", "-i", f"{source}{separator}s={width}x{height}", "-frames:v", "1",
            "-update", "1", str(path),
        )  # fmt: skip
        return path

    return make


@dataclass(frozen=True)
class Gray:
    """One frame as 8-bit luma."""

    width: int
    height: int
    pixels: bytes

    def diff(self, other: Gray, box: tuple[float, float, float, float] = (0, 0, 1, 1)) -> float:
        """Mean absolute difference inside ``box`` = (left, top, right, bottom) as shares of
        the frame."""
        assert (self.width, self.height) == (other.width, other.height)
        left, right = round(box[0] * self.width), round(box[2] * self.width)
        top, bottom = round(box[1] * self.height), round(box[3] * self.height)
        total = 0
        for y in range(top, bottom):
            row = y * self.width
            a = self.pixels[row + left : row + right]
            b = other.pixels[row + left : row + right]
            total += sum(abs(p - q) for p, q in zip(a, b, strict=True))
        return total / max(1, (right - left) * (bottom - top))

    def mean(self, box: tuple[float, float, float, float] = (0, 0, 1, 1)) -> float:
        return self.diff(Gray(self.width, self.height, bytes(len(self.pixels))), box)


# Test modules cannot import this file under --import-mode=importlib, so the helpers travel
# as fixtures.


@pytest.fixture
def run_ffmpeg_tool() -> Callable[..., bytes]:
    return ffmpeg


@pytest.fixture
def video_frame() -> Callable[[Path, float], Gray]:
    """``video_frame(path, at_s)``: the frame of a video shown at ``at_s`` seconds."""

    def frame(path: Path, at_s: float) -> Gray:
        info = probe_video("ffprobe", path)
        # -ss after -i decodes from the start: the exact frame, not the nearest keyframe
        data = ffmpeg(
            "-i", str(path), "-ss", f"{at_s:.3f}", "-frames:v", "1", "-f", "rawvideo",
            "-pix_fmt", "gray", "-",
        )  # fmt: skip
        assert len(data) == info.width * info.height, f"no frame at {at_s}s in {path.name}"
        return Gray(info.width, info.height, data)

    return frame


@pytest.fixture
def image_pixels() -> Callable[[Path], Gray]:
    """``image_pixels(path)``: a still image as luma."""

    def pixels(path: Path) -> Gray:
        info = probe_image("ffprobe", path)
        data = ffmpeg("-i", str(path), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-")
        assert len(data) == info.width * info.height, f"{path.name}: unexpected decoded size"
        return Gray(info.width, info.height, data)

    return pixels
