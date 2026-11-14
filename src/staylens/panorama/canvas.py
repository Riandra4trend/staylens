"""The canvas the image model completes: a small 2:1 equirectangular picture with the photo
projected where it belongs on the sphere and pure green (#00FF00) everywhere else.

Geometry: the photo's centre looks at yaw 0 and the given pitch (degrees, upwards), it spans
``hfov`` degrees across and ``photo_vfov`` degrees from top to bottom. ffmpeg's ``v360`` turns
the output view, not the picture, so the photo is placed at pitch ``p`` with ``pitch=-p``.
"""

from __future__ import annotations

import math
from pathlib import Path

from staylens.config import AppConfig
from staylens.media.ffmpeg import probe_image, run_ffmpeg

CANVAS_WIDTH = 512
CANVAS_HEIGHT = 256
CANVAS_GREEN = "0x00FF00"


def photo_vfov(width: int, height: int, hfov: float) -> float:
    """Vertical field of view (degrees) of a rectilinear photo with horizontal FOV ``hfov``."""
    half = math.radians(hfov / 2)
    return math.degrees(2 * math.atan(math.tan(half) * height / width))


def photo_projection(
    width: int, height: int, *, hfov: float, pitch: float, sphere_width: int
) -> str:
    """Filter chain that places a ``width`` x ``height`` photo on a sphere ``sphere_width``
    wide, transparent outside the photo. A photo much sharper than the sphere is first scaled
    down with lanczos to the sphere's resolution at the photo's centre, because v360 samples
    with a small kernel and would alias a large reduction."""
    filters = []
    needed = sphere_width / 360  # sphere pixels per degree
    focal = (width / 2) / math.tan(math.radians(hfov / 2))
    have = focal * math.pi / 180  # photo pixels per degree at its centre
    if have > needed * 1.05:
        new_width = max(2, 2 * math.ceil(width * needed / have / 2))
        new_height = max(2, 2 * math.ceil(height * needed / have / 2))
        filters.append(f"scale={new_width}:{new_height}:flags=lanczos")
    filters.append(
        f"v360=input=flat:output=equirect:ih_fov={hfov:.5f}:"
        f"iv_fov={photo_vfov(width, height, hfov):.5f}:pitch={-pitch:.5f}:"
        f"w={sphere_width}:h={sphere_width // 2}:interp=cubic:alpha_mask=1"
    )
    filters.append("format=rgba")
    return ",".join(filters)


def make_canvas(
    photo_path: Path, out_png: Path, *, hfov: float, pitch: float, cfg: AppConfig
) -> None:
    """Write the 512x256 canvas PNG for ``photo_path`` to ``out_png``."""
    info = probe_image(cfg.tools.ffprobe, photo_path)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    project = photo_projection(
        info.width, info.height, hfov=hfov, pitch=pitch, sphere_width=CANVAS_WIDTH
    )
    # Paths only appear as -i/output arguments, never inside the filter graph, so absolute
    # Windows paths are safe here.
    run_ffmpeg(
        cfg.tools.ffmpeg,
        [
            "-i",
            str(photo_path),
            "-filter_complex",
            f"color=c={CANVAS_GREEN}:s={CANVAS_WIDTH}x{CANVAS_HEIGHT}[bg];[0]{project}[p];"
            "[bg][p]overlay=format=auto,format=rgb24",
            "-frames:v",
            "1",
            "-update",
            "1",
            str(out_png),
        ],
        cwd=out_png.parent,
    )
