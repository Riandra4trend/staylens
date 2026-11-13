"""FFmpeg/FFprobe process helpers shared by the video renderer and the tour builder.

Commands run with ``cwd`` set to a working directory and relative file names, so filter graphs
never contain Windows drive letters (``C:`` would need escaping inside filter arguments).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from staylens.errors import MediaError, ToolNotFoundError


@dataclass(frozen=True)
class ImageInfo:
    width: int
    height: int
    codec: str


@dataclass(frozen=True)
class VideoInfo:
    width: int
    height: int
    duration_s: float
    fps: float
    video_codec: str
    has_audio: bool


def resolve_tool(name: str) -> str:
    """Absolute path of an external program, or ToolNotFoundError naming it."""
    path = shutil.which(name)
    if path is None:
        candidate = Path(name)
        if candidate.is_file():
            return str(candidate)
        raise ToolNotFoundError(f"{name!r} was not found on PATH")
    return path


def run_ffmpeg(
    ffmpeg: str, args: list[str], *, cwd: Path, timeout_s: float = 1800.0
) -> subprocess.CompletedProcess[str]:
    """Run ``ffmpeg -y -hide_banner -loglevel error <args>`` in ``cwd``. MediaError carries the
    tail of stderr when it fails."""
    argv = [resolve_tool(ffmpeg), "-y", "-hide_banner", "-loglevel", "error", "-nostdin", *args]
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"ffmpeg timed out after {timeout_s:.0f}s") from exc
    if proc.returncode != 0:
        raise MediaError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.strip()[-800:]}")
    return proc


def _probe(ffprobe: str, path: Path) -> dict[str, object]:
    argv = [
        resolve_tool(ffprobe),
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(path),
    ]
    proc = subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )
    if proc.returncode != 0:
        raise MediaError(f"ffprobe cannot read {path.name}: {proc.stderr.strip()[-300:]}")
    data = json.loads(proc.stdout or "{}")
    if not isinstance(data, dict):
        raise MediaError(f"ffprobe printed no data for {path.name}")
    return data


def probe_image(ffprobe: str, path: Path) -> ImageInfo:
    data = _probe(ffprobe, path)
    streams = data.get("streams")
    if isinstance(streams, list):
        for stream in streams:
            if stream.get("codec_type") == "video" and stream.get("width"):
                return ImageInfo(
                    width=int(stream["width"]),
                    height=int(stream["height"]),
                    codec=str(stream.get("codec_name", "")),
                )
    raise MediaError(f"{path.name} holds no image")


def _fraction(value: str) -> float:
    num, _, den = value.partition("/")
    try:
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe_video(ffprobe: str, path: Path) -> VideoInfo:
    data = _probe(ffprobe, path)
    streams = data.get("streams")
    fmt = data.get("format")
    video = None
    has_audio = False
    if isinstance(streams, list):
        for stream in streams:
            if stream.get("codec_type") == "video" and video is None:
                video = stream
            elif stream.get("codec_type") == "audio":
                has_audio = True
    if video is None or not isinstance(fmt, dict):
        raise MediaError(f"{path.name} holds no video stream")
    return VideoInfo(
        width=int(video["width"]),
        height=int(video["height"]),
        duration_s=float(fmt.get("duration") or video.get("duration") or 0.0),
        fps=_fraction(str(video.get("avg_frame_rate") or "0/1")),
        video_codec=str(video.get("codec_name", "")),
        has_audio=has_audio,
    )
