"""Render a storyboard into a film: look-around shots, crossfades, on-screen text, end card.

Two stages, so the expensive one is paid once per picture:

1. Each shot is rendered clean (no text) into ``video/shots/<key>.mp4`` from one of two
   sources. A flat photo: ffmpeg's ``v360`` treats it as a flat view with the assumed field
   of view and re-projects it through the virtual camera ``lookaround`` planned inside it. A
   360 sphere made from the photo (``panorama``): ``v360`` reads it as equirectangular and the
   camera starts on the real photo and turns ``video.pano_sweep_deg`` into the generated
   surroundings. Either way ``sendcmd`` moves the camera every frame. The key is a hash of
   everything that shapes the pixels (source bytes, flat or sphere, camera path, sweep, frame
   size, rate, length), so the teaser and the full film, and every later run, share the same
   clips, and a regenerated sphere is rendered again.
2. One ffmpeg run lays text over the clips, crossfades them, appends the end card, adds the
   teaser watermark and the optional music, and encodes the deliverable.

Constraints that shaped the code:
- ffmpeg runs in ``lead_dir/video`` and every name in a filter graph is relative: a Windows
  drive letter (``C:``) inside a filter argument would be read as an option separator.
- All text goes through ``textfile=`` with ``expansion=none``: quotes, colons, percent signs
  and backslashes in a property name are then plain characters, never filter syntax.
- drawtext cannot wrap or measure, so lines are broken here from the font's own widths, and
  each text block is drawn on a transparent card the size of its panel. The card is what
  fades, which keeps panel and letters together.
- ``v360`` re-projects in RGB, so the photo's colour detail is not halved again before the
  picture is enlarged, and the result is converted to BT.709 limited range explicitly: an
  untagged conversion would use BT.601 and shift colours on HD players.
- The composition graph grows with the number of shots and would overflow the Windows command
  line, so it is read from a file with ``-/filter_complex`` (ffmpeg 7 or newer).
- The film is written under a temporary name and takes its final name only after ``qa``
  passed, so a later pipeline step can never pick up a broken render.
"""

from __future__ import annotations

import logging
import math
import shutil
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from staylens.config import AppConfig
from staylens.errors import ConfigError, MediaError
from staylens.media.ffmpeg import probe_video, run_ffmpeg
from staylens.schemas.media import (
    LocalPanorama,
    LocalPhoto,
    RenderedVideo,
    Shot,
    Storyboard,
    VideoVariant,
)
from staylens.storage.io import canonical_json, sha256_file, sha256_text
from staylens.video.fonts import FontMetrics, find_font, fit_text, load_font_metrics, staged_font
from staylens.video.lookaround import CameraPath, plan_camera_path, plan_sphere_path, sphere_turn
from staylens.video.qa import check_video

log = logging.getLogger(__name__)

VIDEO_DIR = "video"
SHOTS_DIR = "shots"
RENDER_VERSION = 1  # part of every shot key: raise it when the shot filter chain changes

END_CARD_S = 3.0
SHOT_CRF = 14  # intermediates are re-encoded once more, so they are kept near-lossless
SHOT_PRESET = "veryfast"
# v360 rebuilds its sampling table for every frame of a moving camera, and the kernel is most
# of that cost: spline16 renders a third faster than lanczos and measured 44.7 dB PSNR against
# it on a listing photo, a difference nobody can see.
INTERPOLATION = "spline16"
OVERSAMPLE = 1.25  # photo pixels kept per output pixel before v360 samples (it does not filter)
POSTER_AT = 0.4  # position inside the first shot the poster frame is taken from
AUDIO_BITRATE = "160k"
MUSIC_FADE_IN_S = 1.0
MUSIC_FADE_OUT_S = 2.0
COLOR_TAGS = [
    "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
    "-color_range", "tv",
]  # fmt: skip
TO_BT709 = "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"

# Text layout, in units of the frame's short edge / 1080 unless noted.
TITLE_SIZE, TITLE_MIN_SIZE = 84, 46
TAGLINE_SIZE, TAGLINE_MIN_SIZE = 42, 28
LABEL_SIZE, LABEL_MIN_SIZE = 46, 32
CAPTION_SIZE, CAPTION_MIN_SIZE = 34, 26
CLOSING_SIZE, CLOSING_MIN_SIZE = 44, 30
PANEL_PAD_X, PANEL_PAD_Y = 26, 20
CAP_HEIGHT, DESCENT, LINE_ADVANCE, GROUP_GAP = 0.72, 0.24, 1.28, 0.5  # in font sizes
SIDE_MARGIN = 0.05  # of the frame width
LOWER_THIRD_MARGIN_WIDE, LOWER_THIRD_MARGIN_TALL = 0.08, 0.16  # of the frame height
TITLE_WIDTH = 0.86  # widest title card, of the frame width
PANEL_OPACITY = 0.6
TITLE_START_S, TITLE_END_S, TEXT_FADE_S = 0.3, 3.0, 0.4
MIN_CAPTION_S = 1.0  # a caption that would be up for less than this is not shown at all
WATERMARK_WIDTH, WATERMARK_MAX_HEIGHT, WATERMARK_Y = 0.5, 0.16, 0.27  # of the frame
WATERMARK_OPACITY = 0.5


@dataclass(frozen=True)
class _Line:
    text: str
    size: int
    baseline: float  # distance of the baseline below the top of the block


@dataclass(frozen=True)
class _Block:
    """Lines of text stacked top to bottom, measured with the font's own widths."""

    lines: tuple[_Line, ...]
    width: float
    height: float


@dataclass(frozen=True)
class _Clip:
    file: str  # relative to the video directory
    frames: int


@dataclass(frozen=True)
class _Source:
    """The picture a shot is rendered from: the flat photo or the 360 sphere made from it."""

    path: str  # relative to the lead directory
    width: int
    height: int
    sphere: bool


class _Workspace:
    """Scratch files of one render, named relative to the video directory."""

    def __init__(self, video_dir: Path, name: str) -> None:
        self.video_dir = video_dir
        self.name = name
        self.path = video_dir / name
        self._count = 0

    def write(self, stem: str, text: str) -> str:
        self._count += 1
        name = f"{stem}{self._count}.txt"
        (self.path / name).write_text(text, encoding="utf-8", newline="\n")
        return f"{self.name}/{name}"


def _even(value: float) -> int:
    return max(2, math.ceil(value / 2.0) * 2)


def _hold(frames: int, fps: int) -> list[str]:
    """Filters that turn one decoded picture into ``frames`` frames at ``fps``. The picture is
    decoded once and repeated in memory; frame k gets the time k / fps."""
    return [f"loop=loop={frames - 1}:size=1:start=0", f"settb=1/{fps}", "setpts=N", f"fps={fps}"]


def _stack(groups: list[tuple[list[str], int]], metrics: FontMetrics) -> _Block:
    lines: list[_Line] = []
    top = 0.0
    width = 0.0
    bottom = 0.0
    for texts, size in groups:
        if lines and texts:
            top += GROUP_GAP * size
        for text in texts:
            baseline = top + CAP_HEIGHT * size
            lines.append(_Line(text, size, baseline))
            width = max(width, metrics.width(text, size))
            bottom = baseline + DESCENT * size
            top += LINE_ADVANCE * size
    return _Block(tuple(lines), width, bottom)


def _draw_lines(
    block: _Block, font: str, work: _Workspace, *, x: str, top: float, shadow: bool = False
) -> list[str]:
    """One drawtext filter per line; ``x`` is a drawtext expression, ``top`` the block's y."""
    filters = []
    for line in block.lines:
        extra = ":shadowcolor=black@0.6:shadowx=2:shadowy=2" if shadow else ""
        filters.append(
            f"drawtext=fontfile={font}:textfile={work.write('text', line.text)}:expansion=none:"
            f"fontsize={line.size}:fontcolor=white:x={x}:y={round(top + line.baseline)}:"
            f"y_align=baseline{extra}"
        )
    return filters


def _card(
    block: _Block,
    font: str,
    work: _Workspace,
    *,
    unit: float,
    fps: int,
    seconds: float,
    centred: bool,
    shown_from: float | None = None,
    shown_until: float | None = None,
) -> tuple[str, int, int]:
    """Filter chain that produces a transparent card (panel plus text) lasting ``seconds``,
    and the card's size. ``shown_from`` / ``shown_until`` fade it in and out."""
    pad_x, pad_y = PANEL_PAD_X * unit, PANEL_PAD_Y * unit
    width, height = _even(block.width + 2 * pad_x), _even(block.height + 2 * pad_y)
    filters = [
        f"color=c=black@0.0:s={width}x{height}:r={fps}:d={seconds:.6f}",
        "format=rgba",
        f"drawbox=x=0:y=0:w=iw:h=ih:color=black@{PANEL_OPACITY}:t=fill:replace=1",
        *_draw_lines(
            block, font, work, x="(w-text_w)/2" if centred else str(round(pad_x)), top=pad_y
        ),
    ]
    if shown_from is not None:
        filters.append(f"fade=t=in:st={shown_from:.3f}:d={TEXT_FADE_S}:alpha=1")
    if shown_until is not None:
        filters.append(f"fade=t=out:st={shown_until - TEXT_FADE_S:.3f}:d={TEXT_FADE_S}:alpha=1")
    return ",".join(filters), width, height


# ---------------------------------------------------------------- shots


def _prescale(source: _Source, path: CameraPath, out_width: int) -> tuple[int, int] | None:
    """Size to shrink the source to before v360 samples it, or None to use it as it is. v360
    picks pixels without low-pass filtering, so a source much denser than the output shimmers
    while the camera moves. The window's centre has ``out_width / (2 tan(h_fov / 2))`` output
    pixels per radian; a flat photo has ``width / (2 tan(photo_h_fov / 2))`` there, a sphere
    ``width / 360`` per degree everywhere along the horizon."""
    narrowest = min(math.tan(math.radians(pose.h_fov) / 2.0) for pose in (path.start, path.end))
    if source.sphere:
        needed = OVERSAMPLE * math.pi * out_width / narrowest
    else:
        photo_extent = math.tan(math.radians(path.photo_h_fov) / 2.0)
        needed = OVERSAMPLE * out_width * photo_extent / narrowest
    if source.width <= needed * 1.15:
        return None
    width = _even(needed)
    return width, _even(source.height * width / source.width)


def _wrapped_yaw(yaw: float) -> float:
    """``yaw`` folded into [-180, 180), the range v360 accepts."""
    return (yaw + 180.0) % 360.0 - 180.0


def _camera_commands(path: CameraPath, seconds: float) -> str | None:
    """sendcmd script that moves v360 along ``path`` (``TI`` runs 0..1 over the clip), matching
    ``CameraPath.pose_at``; None for a camera that does not move. A sphere turn may leave
    [-180, 180], so its yaw is then folded back with ``mod`` (which floors, like Python's
    ``%``); the folded angle is the same direction, so the picture does not jump."""
    commands = []
    if path.start.yaw != path.end.yaw:
        yaw = f"lerp({path.start.yaw:.5f},{path.end.yaw:.5f},TI)"
        if max(abs(path.start.yaw), abs(path.end.yaw)) > 180.0:
            yaw = f"mod({yaw}+180,360)-180"
        commands.append(f"[expr] v360 yaw '{yaw}'")
    if path.start.pitch != path.end.pitch:
        commands.append(f"[expr] v360 pitch 'lerp({path.start.pitch:.5f},{path.end.pitch:.5f},TI)'")
    if path.start.d_fov != path.end.d_fov:
        first = math.tan(math.radians(path.start.d_fov) / 2.0)
        ratio = math.tan(math.radians(path.end.d_fov) / 2.0) / first
        commands.append(f"[expr] v360 d_fov '2*atan({first:.7f}*pow({ratio:.7f},TI))*180/PI'")
    if not commands:
        return None
    return f"0.0-{seconds:.6f} " + ", ".join(commands) + ";"


def _shot_key(
    source_sha: str,
    path: CameraPath,
    size: tuple[int, int],
    fps: int,
    frames: int,
    *,
    turn: tuple[float, int] | None = None,
) -> str:
    """Cache key of a clean shot. ``turn`` is (sweep in degrees, direction) for a shot
    rendered from a sphere; its source hash is then filed under another name, so a flat and a
    sphere shot never share a key, and flat keys stay what they were before spheres existed."""
    identity: dict[str, object] = {
        "v": RENDER_VERSION,
        "photo" if turn is None else "sphere": source_sha,
        "path": asdict(path),
        "size": size,
        "fps": fps,
        "frames": frames,
        "interp": INTERPOLATION,
        "crf": SHOT_CRF,
    }
    if turn is not None:
        identity["sweep"], identity["direction"] = turn
    return sha256_text(canonical_json(identity))[:24]


def _render_shot(
    photo: LocalPhoto,
    panorama: LocalPanorama | None,
    path: CameraPath,
    size: tuple[int, int],
    frames: int,
    lead_dir: Path,
    work: _Workspace,
    cfg: AppConfig,
) -> _Clip:
    """The clean clip for one shot, rendered unless an identical one is already cached. With a
    ``panorama`` the shot comes from that sphere, otherwise from the flat photo."""
    if panorama is None:
        source = _Source(photo.path, photo.width, photo.height, sphere=False)
    else:
        source = _Source(panorama.path, panorama.width, panorama.height, sphere=True)
    file = lead_dir / source.path
    if not file.is_file():
        what = "the sphere of photo" if source.sphere else "photo"
        raise MediaError(f"{what} {photo.index} is missing on disk: {file}")
    fps = cfg.video.fps
    width, height = size
    turn = (cfg.video.pano_sweep_deg, sphere_turn(path.requested)) if source.sphere else None
    key = _shot_key(sha256_file(file), path, size, fps, frames, turn=turn)
    clip = _Clip(f"{SHOTS_DIR}/{key}.mp4", frames)
    target = work.video_dir / clip.file
    if target.is_file():
        log.info("shot for photo %d: cached (%s)", photo.index, key)
        return clip
    filters = []
    prescale = _prescale(source, path, width)
    if prescale is not None:
        filters.append(f"scale={prescale[0]}:{prescale[1]}:flags=lanczos")
    filters += ["format=gbrp", *_hold(frames, fps)]
    commands = _camera_commands(path, frames / fps)
    if commands is not None:
        filters.append(f"sendcmd=f={work.write('camera', commands)}")
    if source.sphere:
        projection = "input=equirect"
    else:
        projection = f"input=flat:ih_fov={path.photo_h_fov:.5f}:iv_fov={path.photo_v_fov:.5f}"
    # reset_rot=1: without it every yaw/pitch command turns the camera further from where the
    # previous one left it instead of setting the angle
    filters.append(
        f"v360={projection}:"
        f"output=flat:d_fov={path.start.d_fov:.5f}:w={width}:h={height}:"
        f"yaw={_wrapped_yaw(path.start.yaw):.5f}:pitch={path.start.pitch:.5f}:reset_rot=1:"
        f"interp={INTERPOLATION}"
    )
    filters.append(TO_BT709)
    partial = f"{work.name}/{key}.mp4"
    started = time.perf_counter()
    run_ffmpeg(
        cfg.tools.ffmpeg,
        [
            "-i",
            Path("..", source.path).as_posix(),
            "-vf",
            ",".join(filters),
            "-frames:v",
            str(frames),
            "-r",
            str(fps),
            "-an",
            "-c:v",
            "libx264",
            "-crf",
            str(SHOT_CRF),
            "-preset",
            SHOT_PRESET,
            "-pix_fmt",
            "yuv420p",
            *COLOR_TAGS,
            partial,
        ],
        cwd=work.video_dir,
    )
    (work.video_dir / partial).replace(target)
    log.info(
        "shot for photo %d%s: %s over %d frames at %dx%d rendered in %.1fs%s",
        photo.index,
        " (sphere)" if source.sphere else "",
        path.motion,
        frames,
        width,
        height,
        time.perf_counter() - started,
        f" (asked for {path.requested})" if path.degraded else "",
    )
    return clip


def _poster(clip: _Clip, name: str, video_dir: Path, cfg: AppConfig) -> None:
    at = clip.frames * POSTER_AT / cfg.video.fps
    run_ffmpeg(
        cfg.tools.ffmpeg,
        [
            "-ss",
            f"{at:.3f}",
            "-i",
            clip.file,
            "-frames:v",
            "1",
            # JPEG is full-range BT.601 by definition; the clip is limited-range BT.709.
            # Without accurate rounding the scaler leaves neutral greys two levels green.
            "-vf",
            "scale=in_color_matrix=bt709:in_range=tv:out_color_matrix=bt601:out_range=pc:"
            "flags=bicubic+accurate_rnd+full_chroma_int",
            "-q:v",
            "3",
            "-update",
            "1",
            name,
        ],
        cwd=video_dir,
    )


# ---------------------------------------------------------------- composition


def _shot_overlays(
    position: int,
    shot: Shot,
    storyboard: Storyboard,
    clip: _Clip,
    size: tuple[int, int],
    font: str,
    metrics: FontMetrics,
    work: _Workspace,
    fps: int,
    transition_s: float,
) -> list[tuple[str, int, int]]:
    """(card chain, x, y) for every text card laid over one shot. The opening shot shows the
    title first and its own caption once the title has gone. A caption fades in after the
    middle of the crossfade into its shot and is gone by the middle of the crossfade out of
    it, so two captions are never on screen together."""
    width, height = size
    unit = min(width, height) / 1080.0
    seconds = clip.frames / fps
    overlays: list[tuple[str, int, int]] = []
    caption_from = transition_s / 2.0
    caption_until = seconds - transition_s / 2.0
    if position == 0:
        title_until = min(TITLE_END_S, shot.duration_s * 0.8)
        max_width = width * TITLE_WIDTH - 2 * PANEL_PAD_X * unit
        groups = [
            fit_text(
                storyboard.title,
                metrics,
                size=round(TITLE_SIZE * unit),
                min_size=round(TITLE_MIN_SIZE * unit),
                max_width=max_width,
                max_lines=3,
            )
        ]
        if storyboard.tagline.strip():
            groups.append(
                fit_text(
                    storyboard.tagline,
                    metrics,
                    size=round(TAGLINE_SIZE * unit),
                    min_size=round(TAGLINE_MIN_SIZE * unit),
                    max_width=max_width,
                    max_lines=3,
                )
            )
        chain, card_w, card_h = _card(
            _stack(groups, metrics),
            font,
            work,
            unit=unit,
            fps=fps,
            seconds=seconds,
            centred=True,
            shown_from=TITLE_START_S,
            shown_until=title_until,
        )
        overlays.append((chain, (width - card_w) // 2, (height - card_h) // 2))
        caption_from = title_until + TEXT_FADE_S / 2.0

    if caption_until - caption_from < MIN_CAPTION_S:
        return overlays

    side = width * SIDE_MARGIN
    max_width = width - 2 * side - 2 * PANEL_PAD_X * unit
    groups = [
        fit_text(
            shot.label,
            metrics,
            size=round(LABEL_SIZE * unit),
            min_size=round(LABEL_MIN_SIZE * unit),
            max_width=max_width,
            max_lines=2,
        )
    ]
    if shot.caption.strip():
        groups.append(
            fit_text(
                shot.caption,
                metrics,
                size=round(CAPTION_SIZE * unit),
                min_size=round(CAPTION_MIN_SIZE * unit),
                max_width=max_width,
                max_lines=3,
            )
        )
    chain, card_w, card_h = _card(
        _stack(groups, metrics),
        font,
        work,
        unit=unit,
        fps=fps,
        seconds=seconds,
        centred=False,
        shown_from=caption_from,
        shown_until=caption_until,
    )
    margin = LOWER_THIRD_MARGIN_TALL if height > width else LOWER_THIRD_MARGIN_WIDE
    overlays.append((chain, _even(side), _even(height * (1.0 - margin) - card_h)))
    return overlays


def _end_card(
    source: int,
    storyboard: Storyboard,
    frames: int,
    size: tuple[int, int],
    font: str,
    metrics: FontMetrics,
    work: _Workspace,
    fps: int,
) -> str:
    """Filter chain for the end card: the opening photo blurred and dimmed, with the title
    and the closing line. The dimming keeps a floor of brightness so the card is never black."""
    width, height = size
    unit = min(width, height) / 1080.0
    max_width = width * TITLE_WIDTH
    groups = [
        fit_text(
            storyboard.title,
            metrics,
            size=round(TITLE_SIZE * unit),
            min_size=round(TITLE_MIN_SIZE * unit),
            max_width=max_width,
            max_lines=3,
        )
    ]
    if storyboard.closing_line.strip():
        groups.append(
            fit_text(
                storyboard.closing_line,
                metrics,
                size=round(CLOSING_SIZE * unit),
                min_size=round(CLOSING_MIN_SIZE * unit),
                max_width=max_width,
                max_lines=3,
            )
        )
    block = _stack(groups, metrics)
    small_w, small_h = _even(width / 8), _even(height / 8)
    filters = [
        f"[{source}:v]scale={width}:{height}:force_original_aspect_ratio=increase",
        f"crop={width}:{height}",
        f"scale={small_w}:{small_h}",
        "gblur=sigma=4",
        f"scale={width}:{height}:flags=bicubic",
        "setsar=1",
        "format=rgb24",
        "lutrgb=r=val*0.38+26:g=val*0.38+29:b=val*0.38+34",
        *_hold(frames, fps),
        *_draw_lines(
            block, font, work, x="(w-text_w)/2", top=(height - block.height) / 2.0, shadow=True
        ),
        TO_BT709,
    ]
    return ",".join(filters)


def _watermark(
    text: str, size: tuple[int, int], font: str, metrics: FontMetrics, work: _Workspace
) -> str:
    width, height = size
    per_unit = metrics.width(text, 1.0)
    font_size = height * WATERMARK_MAX_HEIGHT
    if per_unit > 0:
        font_size = min(font_size, width * WATERMARK_WIDTH / per_unit)
    font_size = max(8, round(font_size))
    return (
        f"drawtext=fontfile={font}:textfile={work.write('mark', text)}:expansion=none:"
        f"fontsize={font_size}:fontcolor=white@{WATERMARK_OPACITY}:"
        f"borderw={max(1, font_size // 30)}:bordercolor=black@{WATERMARK_OPACITY * 0.7:.2f}:"
        f"x=(w-text_w)/2:y={round(height * WATERMARK_Y)}:y_align=baseline"
    )


def _music_file(cfg: AppConfig) -> Path | None:
    if not cfg.video.music:
        return None
    music = Path(cfg.video.music).expanduser().resolve()
    if not music.is_file():
        raise ConfigError(f"video.music does not exist: {music}")
    return music


def _compose(
    storyboard: Storyboard,
    shots: list[Shot],
    clips: list[_Clip],
    end_photo: LocalPhoto,
    size: tuple[int, int],
    variant: VideoVariant,
    output: str,
    font: str,
    metrics: FontMetrics,
    work: _Workspace,
    cfg: AppConfig,
) -> int:
    """Run the final encode into ``output`` and return the film's length in frames."""
    fps = cfg.video.fps
    transition = round(cfg.video.transition_s * fps)
    end_frames = round(END_CARD_S * fps)
    args: list[str] = []
    graph: list[str] = []
    streams: list[str] = []
    lengths: list[int] = []
    for position, (shot, clip) in enumerate(zip(shots, clips, strict=True)):
        args += ["-i", clip.file]
        current = f"[c{position}]"
        graph.append(f"[{position}:v]fps={fps},format=yuv420p,setsar=1{current}")
        overlays = _shot_overlays(
            position, shot, storyboard, clip, size, font, metrics, work, fps, transition / fps
        )
        for number, (chain, x, y) in enumerate(overlays):
            card, out = f"[k{position}_{number}]", f"[s{position}_{number}]"
            graph.append(f"{chain}{card}")
            graph.append(f"{current}{card}overlay=x={x}:y={y}:eof_action=pass{out}")
            current = out
        streams.append(current)
        lengths.append(clip.frames)

    args += ["-i", Path("..", end_photo.path).as_posix()]
    graph.append(
        _end_card(len(clips), storyboard, end_frames, size, font, metrics, work, fps) + "[end]"
    )
    streams.append("[end]")
    lengths.append(end_frames)

    total = lengths[0]
    if transition == 0:
        graph.append(f"{''.join(streams)}concat=n={len(streams)}:v=1:a=0[film]")
        total = sum(lengths)
    else:
        current = streams[0]
        for number, (stream, length) in enumerate(zip(streams[1:], lengths[1:], strict=True)):
            out = "[film]" if number == len(streams) - 2 else f"[x{number}]"
            graph.append(
                f"{current}{stream}xfade=transition=fade:duration={transition / fps:.6f}:"
                f"offset={(total - transition) / fps:.6f}{out}"
            )
            total += length - transition
            current = out
    finish = ["format=yuv420p"]
    if variant == "teaser" and cfg.video.watermark_text.strip():
        finish.insert(0, _watermark(cfg.video.watermark_text.strip(), size, font, metrics, work))
    graph.append(f"[film]{','.join(finish)}[v]")

    maps = ["-map", "[v]"]
    audio: list[str] = []
    music = _music_file(cfg)
    if music is not None:
        seconds = total / fps
        fade_out = min(MUSIC_FADE_OUT_S, seconds / 2.0)
        args += ["-stream_loop", "-1", "-i", str(music)]
        graph.append(
            f"[{len(clips) + 1}:a]atrim=duration={seconds:.6f},asetpts=PTS-STARTPTS,"
            f"volume={cfg.video.music_volume:.3f},"
            f"afade=t=in:st=0:d={min(MUSIC_FADE_IN_S, seconds / 2.0):.3f},"
            f"afade=t=out:st={seconds - fade_out:.3f}:d={fade_out:.3f}[a]"
        )
        maps += ["-map", "[a]"]
        audio = ["-c:a", "aac", "-b:a", AUDIO_BITRATE]
    run_ffmpeg(
        cfg.tools.ffmpeg,
        [
            *args,
            # the graph goes through a file: a long film would overflow the command line
            "-/filter_complex",
            work.write("graph", ";\n".join(graph)),
            *maps,
            "-c:v",
            "libx264",
            "-crf",
            str(cfg.video.teaser_crf if variant == "teaser" else cfg.video.crf),
            "-preset",
            cfg.video.preset,
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            *COLOR_TAGS,
            *audio,
            "-movflags",
            "+faststart",
            output,
        ],
        cwd=work.video_dir,
    )
    return total


def shots_in(storyboard: Storyboard, cfg: AppConfig, variant: VideoVariant) -> list[Shot]:
    """The shots a variant shows. The full film: up to ``video.full_shots``. The teaser: the
    opening shots of that film plus its closing shot, ``video.teaser_shots`` in all, because a
    walk ends on the highlight (the pool, the view) and a teaser without it undersells the
    property."""
    full = storyboard.shots[: cfg.video.full_shots]
    limit = cfg.video.teaser_shots
    if variant == "full" or len(full) <= limit:
        return full
    return [*full[: limit - 1], full[-1]]


def film_duration_s(storyboard: Storyboard, cfg: AppConfig, variant: VideoVariant) -> float:
    """Length of the film ``render_video`` makes: every shot for its own duration, then the
    end card. Crossfades overlap neighbours and add nothing."""
    fps = cfg.video.fps
    frames = sum(round(shot.duration_s * fps) for shot in shots_in(storyboard, cfg, variant))
    return (frames + round(END_CARD_S * fps)) / fps


def render_video(
    storyboard: Storyboard,
    photos: list[LocalPhoto],
    lead_dir: Path,
    cfg: AppConfig,
    *,
    variant: VideoVariant,
    aspect: str,
    panoramas: Mapping[int, LocalPanorama] | None = None,
) -> RenderedVideo:
    """Render ``lead_dir/video/<variant>_<W>x<H>.mp4`` and its poster. The teaser shows the
    shots ``shots_in`` picks under the watermark; the full film up to ``video.full_shots``
    shots without it. A shot whose photo has an entry in ``panoramas`` (by photo index, paths
    relative to ``lead_dir``) is filmed inside that sphere; the end card still uses the
    opening photo. MediaError when the result fails ``check_video``."""
    if aspect not in cfg.video.sizes:
        raise ConfigError(f"no output size configured for aspect {aspect!r} (video.sizes)")
    width, height = size = cfg.video.sizes[aspect]
    if width % 2 or height % 2 or width < 2 or height < 2:
        raise ConfigError(f"video.sizes[{aspect!r}] must be even numbers, got {width}x{height}")
    shots = shots_in(storyboard, cfg, variant)
    by_index = {photo.index: photo for photo in photos}
    unknown = sorted({shot.photo for shot in shots} - by_index.keys())
    if unknown:
        raise MediaError(f"the storyboard uses photos that do not exist: {unknown}")
    _music_file(cfg)  # a wrong music path should fail before minutes of rendering, not after
    font_file = find_font(cfg)
    metrics = load_font_metrics(font_file)
    fps = cfg.video.fps
    transition = round(cfg.video.transition_s * fps)

    video_dir = lead_dir / VIDEO_DIR
    (video_dir / SHOTS_DIR).mkdir(parents=True, exist_ok=True)
    stem = f"{variant}_{width}x{height}"
    work = _Workspace(video_dir, f"work_{stem}")
    shutil.rmtree(work.path, ignore_errors=True)
    work.path.mkdir()
    started = time.perf_counter()
    try:
        clips = []
        for shot in shots:
            photo = by_index[shot.photo]
            panorama = panoramas.get(shot.photo) if panoramas else None
            if panorama is None:
                path = plan_camera_path(
                    photo.width,
                    photo.height,
                    width,
                    height,
                    shot.motion,
                    assumed_hfov=cfg.video.assumed_hfov,
                    view_hfov=cfg.video.view_hfov,
                )
            else:
                path = plan_sphere_path(
                    width,
                    height,
                    shot.motion,
                    photo_yaw=panorama.photo_yaw,
                    photo_pitch=panorama.photo_pitch,
                    view_hfov=cfg.video.view_hfov,
                    sweep_deg=cfg.video.pano_sweep_deg,
                )
            frames = round(shot.duration_s * fps) + transition
            clips.append(_render_shot(photo, panorama, path, size, frames, lead_dir, work, cfg))
        _poster(clips[0], f"{stem}.jpg", video_dir, cfg)
        rendering = f"{stem}.rendering.mp4"
        with staged_font(font_file, work.path) as font_name:
            total = _compose(
                storyboard,
                shots,
                clips,
                by_index[shots[0].photo],
                size,
                variant,
                rendering,
                f"{work.name}/{font_name}",
                metrics,
                work,
                cfg,
            )
    finally:
        shutil.rmtree(work.path, ignore_errors=True)

    problems = check_video(
        video_dir / rendering, cfg, expect_size=size, expect_duration_s=total / fps
    )
    if problems:
        raise MediaError(
            f"{VIDEO_DIR}/{rendering} failed its checks and was not published (kept for "
            "inspection): " + "; ".join(problems)
        )
    final = video_dir / f"{stem}.mp4"
    (video_dir / rendering).replace(final)
    info = probe_video(cfg.tools.ffprobe, final)
    log.info(
        "%s %s: %d shots, %.1fs, %.1f MB, rendered in %.1fs",
        variant,
        aspect,
        len(shots),
        info.duration_s,
        final.stat().st_size / 1e6,
        time.perf_counter() - started,
    )
    return RenderedVideo(
        variant=variant,
        aspect=aspect,
        path=f"{VIDEO_DIR}/{stem}.mp4",
        poster_path=f"{VIDEO_DIR}/{stem}.jpg",
        duration_s=info.duration_s,
        width=info.width,
        height=info.height,
        size_bytes=final.stat().st_size,
    )
