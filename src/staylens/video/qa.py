"""Checks a rendered film must pass before it is handed on.

A render can "succeed" and still be unusable: the wrong frame size, a truncated file, a pixel
format phones refuse to play, or a stretch of black where an input went missing. ``check_video``
reads the facts with ffprobe and scans the picture with ffmpeg's blackdetect, and returns the
problems in plain words; an empty list means the file is fit to publish.

Black is judged strictly (a frame counts only when nearly all of it is nearly black) so a night
photo or the dark end card is not mistaken for a hole in the film.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from staylens.config import AppConfig
from staylens.errors import MediaError
from staylens.media.ffmpeg import resolve_tool, run_ffmpeg

EXPECTED_CODEC = "h264"
EXPECTED_PIXEL_FORMAT = "yuv420p"
MAX_BLACK_S = 1.0  # a longer run of black frames is reported
BLACK_PIXEL_THRESHOLD = 0.05  # luma share below which a pixel is black
BLACK_PICTURE_SHARE = 0.98  # share of black pixels that makes a frame black

_BLACK_EVENT = re.compile(r"lavfi\.black_(start|end)=([0-9.]+)")


def _probe(ffprobe: str, path: Path) -> tuple[dict[str, object], float]:
    """(first video stream, container duration in seconds) as ffprobe reports them."""
    proc = subprocess.run(
        [
            resolve_tool(ffprobe),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,pix_fmt,width,height:format=duration",
            "-print_format",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise MediaError(f"ffprobe cannot read {path.name}: {proc.stderr.strip()[-300:]}")
    data = json.loads(proc.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise MediaError(f"{path.name} holds no video stream")
    try:
        duration = float(data.get("format", {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    return streams[0], duration


def black_stretches(
    events: list[tuple[str, float]], duration_s: float, min_s: float = MAX_BLACK_S
) -> list[tuple[float, float]]:
    """(start, end) of each black run of at least ``min_s`` seconds, from blackdetect's
    start/end events; a run still open when the film ends lasts until ``duration_s``."""
    runs: list[tuple[float, float]] = []
    start: float | None = None
    for kind, at in events:
        if kind == "start":
            start = at
        elif start is not None:
            runs.append((start, at))
            start = None
    if start is not None:
        runs.append((start, max(start, duration_s)))
    return [(begin, end) for begin, end in runs if end - begin >= min_s]


def _black_events(ffmpeg: str, path: Path) -> list[tuple[str, float]]:
    # blackdetect logs only runs of at least d seconds, on a log run_ffmpeg silences; the
    # frame metadata it sets marks every run, and the metadata filter prints it to stdout.
    proc = run_ffmpeg(
        ffmpeg,
        [
            "-i",
            path.name,
            "-an",
            "-vf",
            f"blackdetect=pic_th={BLACK_PICTURE_SHARE}:pix_th={BLACK_PIXEL_THRESHOLD},"
            "metadata=mode=print:file=-",
            "-f",
            "null",
            "-",
        ],
        cwd=path.parent,
    )
    return [(kind, float(at)) for kind, at in _BLACK_EVENT.findall(proc.stdout)]


def check_video(
    path: Path,
    cfg: AppConfig,
    *,
    expect_size: tuple[int, int],
    expect_duration_s: float,
    tolerance_s: float = 0.5,
) -> list[str]:
    """Problems with the film at ``path``; an empty list means it passed."""
    if not path.is_file() or path.stat().st_size == 0:
        return [f"{path.name} does not exist or is empty"]
    try:
        stream, duration = _probe(cfg.tools.ffprobe, path)
    except MediaError as exc:
        return [str(exc)]
    problems: list[str] = []
    size = (stream.get("width"), stream.get("height"))
    if size != expect_size:
        problems.append(
            f"frame size is {size[0]}x{size[1]}, expected {expect_size[0]}x{expect_size[1]}"
        )
    if abs(duration - expect_duration_s) > tolerance_s:
        problems.append(
            f"duration is {duration:.2f}s, expected {expect_duration_s:.2f}s "
            f"(tolerance {tolerance_s:.2f}s)"
        )
    if stream.get("codec_name") != EXPECTED_CODEC:
        problems.append(f"video codec is {stream.get('codec_name')}, expected {EXPECTED_CODEC}")
    if stream.get("pix_fmt") != EXPECTED_PIXEL_FORMAT:
        problems.append(
            f"pixel format is {stream.get('pix_fmt')}, expected {EXPECTED_PIXEL_FORMAT}"
        )
    for start, end in black_stretches(_black_events(cfg.tools.ffmpeg, path), duration):
        problems.append(f"black picture from {start:.2f}s to {end:.2f}s ({end - start:.2f}s)")
    return problems
