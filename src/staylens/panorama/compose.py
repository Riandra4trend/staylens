"""Finish a generated sphere: match its colours to the real photo, enlarge it, and lay the
real photo back on top at full resolution.

The model returns the photo area too, but softer and in slightly different tones; the real
pixels are what a guest should see there. Two steps keep the seam invisible:

1. Colour match. The generated sphere and the projected photo are rendered small, and for each
   RGB channel the mean and spread inside the photo's footprint give a gain and an offset that
   map the generated tones onto the photo's. The gain is held between 0.75 and 1.33 so a
   footprint that the model filled badly cannot turn the whole sphere into something extreme.
   The correction is applied to the whole generated sphere with ``lutrgb``.
2. Feathered overlay. The photo's alpha is shrunk (erosion) and then blurred, with both scaled
   to the output width. The erosion is about 2.5 blur sigmas, so the mask is already zero where
   the photo's footprint ends: no transparent edge pixels leak in, and the photo fades into the
   generated surroundings over a band of a few degrees while staying fully opaque inside.
"""

from __future__ import annotations

import math
import tempfile
from pathlib import Path

from staylens.config import AppConfig
from staylens.errors import MediaError
from staylens.media.ffmpeg import probe_image, run_ffmpeg
from staylens.panorama.canvas import photo_projection

MATCH_WIDTH = 512  # size of the renders the colour statistics come from
MATCH_HEIGHT = MATCH_WIDTH // 2
GAIN_RANGE = (0.75, 1.33)
INSIDE_ALPHA = 250  # pixels at least this opaque count as inside the footprint
FEATHER_SIGMA_DEG = 1.0  # blur sigma of the photo's edge, in degrees of the sphere
FEATHER_EROSION_SIGMAS = 2.5


def _channel_stats(values: list[int]) -> tuple[float, float]:
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    return mean, math.sqrt(variance)


def colour_match(generated_rgb: bytes, photo_rgba: bytes) -> list[tuple[float, float]]:
    """Per channel (gain, offset) that maps the generated tones inside the photo's footprint
    onto the photo's. Both inputs are the same size: rgb24 and rgba raw pixels."""
    pixels = len(generated_rgb) // 3
    if pixels == 0 or len(photo_rgba) != pixels * 4:
        raise MediaError("colour match: the two renders differ in size")
    inside = [i for i in range(pixels) if photo_rgba[i * 4 + 3] >= INSIDE_ALPHA]
    if len(inside) < 16:
        return [(1.0, 0.0)] * 3
    result = []
    for channel in range(3):
        gen_mean, gen_std = _channel_stats([generated_rgb[i * 3 + channel] for i in inside])
        photo_mean, photo_std = _channel_stats([photo_rgba[i * 4 + channel] for i in inside])
        gain = photo_std / gen_std if gen_std > 1.0 else 1.0
        gain = min(max(gain, GAIN_RANGE[0]), GAIN_RANGE[1])
        result.append((gain, photo_mean - gain * gen_mean))
    return result


def _lut(correction: list[tuple[float, float]]) -> str:
    # lutrgb clips each result to 0..255
    return "lutrgb=" + ":".join(
        f"{name}=val*{gain:.4f}{offset:+.3f}"
        for name, (gain, offset) in zip("rgb", correction, strict=True)
    )


def _raw(cfg: AppConfig, source: Path, chain: str, pix_fmt: str, target: Path) -> bytes:
    run_ffmpeg(
        cfg.tools.ffmpeg,
        ["-i", str(source), "-vf", f"{chain},format={pix_fmt}", "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", pix_fmt, target.name],
        cwd=target.parent,
    )  # fmt: skip
    return target.read_bytes()


def compose_sphere(
    generated: Path,
    photo: Path,
    out_jpg: Path,
    *,
    hfov: float,
    pitch: float,
    output_width: int,
    cfg: AppConfig,
) -> None:
    """Write the finished ``output_width`` x ``output_width/2`` sphere to ``out_jpg``."""
    gen_info = probe_image(cfg.tools.ffprobe, generated)
    if abs(gen_info.width - 2 * gen_info.height) > 2:
        raise MediaError(
            f"generated sphere {generated.name} is {gen_info.width}x{gen_info.height}, not 2:1"
        )
    photo_info = probe_image(cfg.tools.ffprobe, photo)
    out_jpg.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=out_jpg.parent, prefix=".compose-") as tmp:
        work = Path(tmp)
        generated_rgb = _raw(
            cfg,
            generated,
            f"scale={MATCH_WIDTH}:{MATCH_HEIGHT}:flags=area",
            "rgb24",
            work / "generated.rgb",
        )
        small_photo = photo_projection(
            photo_info.width, photo_info.height, hfov=hfov, pitch=pitch, sphere_width=MATCH_WIDTH
        )
        photo_rgba = _raw(cfg, photo, small_photo, "rgba", work / "photo.rgba")
        correction = colour_match(generated_rgb, photo_rgba)

    output_height = output_width // 2
    sigma = max(1.0, FEATHER_SIGMA_DEG * output_width / 360)
    erosions = math.ceil(FEATHER_EROSION_SIGMAS * sigma)
    project = photo_projection(
        photo_info.width, photo_info.height, hfov=hfov, pitch=pitch, sphere_width=output_width
    )
    graph = (
        f"[0]{_lut(correction)},scale={output_width}:{output_height}:flags=lanczos,"
        "format=rgba[bg];"
        f"[1]{project},split[rgb][a];"
        f"[a]alphaextract{',erosion' * erosions},gblur=sigma={sigma:.2f}[mask];"
        "[rgb][mask]alphamerge[photo];"
        "[bg][photo]overlay=format=auto,format=yuvj420p"
    )
    run_ffmpeg(
        cfg.tools.ffmpeg,
        ["-i", str(generated), "-i", str(photo), "-filter_complex", graph, "-frames:v", "1",
         "-q:v", str(cfg.tour.jpeg_quality), "-update", "1", str(out_jpg)],
        cwd=out_jpg.parent,
    )  # fmt: skip
