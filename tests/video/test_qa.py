"""check_video must pass a sound film and name each way a film can be unfit."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from staylens.config import AppConfig, load_config
from staylens.video.qa import black_stretches, check_video

Encode = Callable[..., Path]


@pytest.fixture
def cfg() -> AppConfig:
    return load_config(None, {})


@pytest.fixture
def encode(tmp_path: Path, run_ffmpeg_tool: Callable[..., bytes]) -> Encode:
    """``encode(name, source, *output_options)`` renders a lavfi source into a small file."""

    def make(name: str, source: str, *options: str) -> Path:
        path = tmp_path / name
        codec = options or ("-c:v", "libx264", "-pix_fmt", "yuv420p")
        run_ffmpeg_tool("-f", "lavfi", "-i", source, *codec, str(path))
        return path

    return make


def test_black_runs_are_paired_from_start_and_end_events() -> None:
    events = [("start", 1.0), ("end", 2.5), ("start", 6.0), ("end", 6.4), ("start", 9.0)]
    assert black_stretches(events, 12.0) == [(1.0, 2.5), (9.0, 12.0)]  # 0.4 s is too short
    assert black_stretches(events, 12.0, min_s=0.3) == [(1.0, 2.5), (6.0, 6.4), (9.0, 12.0)]
    assert black_stretches([], 12.0) == []
    assert black_stretches([("end", 3.0)], 12.0) == []  # an end without a start is ignored
    assert black_stretches([("start", 11.5)], 12.0) == []  # still black at the end, but brief


@pytest.mark.media
def test_a_sound_film_passes(cfg: AppConfig, encode: Encode) -> None:
    film = encode("ok.mp4", "testsrc2=s=320x180:r=15:d=3")
    assert check_video(film, cfg, expect_size=(320, 180), expect_duration_s=3.0) == []


@pytest.mark.media
def test_wrong_size_and_duration_are_named(cfg: AppConfig, encode: Encode) -> None:
    film = encode("ok.mp4", "testsrc2=s=320x180:r=15:d=3")
    problems = check_video(film, cfg, expect_size=(180, 320), expect_duration_s=5.0)
    assert problems == [
        "frame size is 320x180, expected 180x320",
        "duration is 3.00s, expected 5.00s (tolerance 0.50s)",
    ]


@pytest.mark.media
def test_duration_tolerance_is_a_boundary(cfg: AppConfig, encode: Encode) -> None:
    film = encode("ok.mp4", "testsrc2=s=320x180:r=15:d=3")
    assert check_video(film, cfg, expect_size=(320, 180), expect_duration_s=3.4) == []
    assert check_video(film, cfg, expect_size=(320, 180), expect_duration_s=3.6) != []
    assert (
        check_video(film, cfg, expect_size=(320, 180), expect_duration_s=3.6, tolerance_s=1.0) == []
    )


@pytest.mark.media
def test_wrong_codec_and_pixel_format_are_named(cfg: AppConfig, encode: Encode) -> None:
    mpeg4 = encode("mpeg4.mp4", "testsrc2=s=320x180:r=15:d=2", "-c:v", "mpeg4")
    assert check_video(mpeg4, cfg, expect_size=(320, 180), expect_duration_s=2.0) == [
        "video codec is mpeg4, expected h264"
    ]
    yuv444 = encode(
        "444.mp4", "testsrc2=s=320x180:r=15:d=2", "-c:v", "libx264", "-pix_fmt", "yuv444p"
    )
    assert check_video(yuv444, cfg, expect_size=(320, 180), expect_duration_s=2.0) == [
        "pixel format is yuv444p, expected yuv420p"
    ]


@pytest.mark.media
def test_a_long_black_stretch_is_reported_with_its_position(cfg: AppConfig, encode: Encode) -> None:
    # 2 s of picture, 2 s of black, 2 s of picture
    film = encode(
        "hole.mp4",
        "testsrc2=s=320x180:r=15:d=6,drawbox=t=fill:c=black:enable='between(t,2,3.99)'",
    )
    problems = check_video(film, cfg, expect_size=(320, 180), expect_duration_s=6.0)
    assert len(problems) == 1
    assert problems[0].startswith("black picture from 2.00s to 4.00s")


@pytest.mark.media
def test_black_until_the_end_is_reported(cfg: AppConfig, encode: Encode) -> None:
    film = encode(
        "tail.mp4", "testsrc2=s=320x180:r=15:d=5,drawbox=t=fill:c=black:enable='gte(t,3)'"
    )
    problems = check_video(film, cfg, expect_size=(320, 180), expect_duration_s=5.0)
    assert len(problems) == 1
    assert problems[0].startswith("black picture from 3.00s to 5.00s")


@pytest.mark.media
def test_brief_black_and_dark_pictures_pass(cfg: AppConfig, encode: Encode) -> None:
    blink = encode(
        "blink.mp4",
        "testsrc2=s=320x180:r=15:d=4,drawbox=t=fill:c=black:enable='between(t,1,1.5)'",
    )
    assert check_video(blink, cfg, expect_size=(320, 180), expect_duration_s=4.0) == []
    # a dim end card: dark grey, not black
    dim = encode("dim.mp4", "color=c=0x1a1d22:s=320x180:r=15:d=3")
    assert check_video(dim, cfg, expect_size=(320, 180), expect_duration_s=3.0) == []
    # a night photo: mostly black with some lit area
    night = encode(
        "night.mp4", "color=c=black:s=320x180:r=15:d=3,drawbox=x=100:y=60:w=80:h=40:c=white:t=fill"
    )
    assert check_video(night, cfg, expect_size=(320, 180), expect_duration_s=3.0) == []


@pytest.mark.media
def test_missing_empty_and_unreadable_files_are_problems_not_crashes(
    cfg: AppConfig, tmp_path: Path
) -> None:
    missing = check_video(tmp_path / "nope.mp4", cfg, expect_size=(320, 180), expect_duration_s=3.0)
    assert missing == ["nope.mp4 does not exist or is empty"]
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    assert check_video(empty, cfg, expect_size=(320, 180), expect_duration_s=3.0) == [
        "empty.mp4 does not exist or is empty"
    ]
    garbage = tmp_path / "garbage.mp4"
    garbage.write_bytes(b"not a video" * 100)
    (problem,) = check_video(garbage, cfg, expect_size=(320, 180), expect_duration_s=3.0)
    assert "garbage.mp4" in problem
