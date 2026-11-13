"""Scene image geometry: where a picture sits on the 360 x 180 degree sphere, and its rendering.

Flat photos. A rectilinear photo with focal length ``f`` (pixels) sends the direction with yaw
``l`` and pitch ``p`` to ``x = f*tan(l)``, ``y = f*tan(p)/cos(l)``. On the sphere the photo
therefore covers ``|l| <= hfov/2`` and ``|p| <= atan(tan(vfov/2) * cos(l))``: straight left and
right edges, but a top and a bottom edge that sag towards the horizon away from the centre (a
barrel). The viewer needs a rectangle in yaw/pitch that it can lock the view to, so a rectangle
is cut out of the barrel. Decisions:

- Sphere size. The full sphere is ``2*pi*f`` pixels wide, which gives the centre of the picture
  exactly the photo's resolution (one photo pixel per sphere pixel; towards the edges the photo
  has more pixels than the sphere needs, never fewer). The photo is first limited to
  ``flat_long_edge``. ffmpeg's v360 filter builds lookup tables for its whole output frame, so
  the render uses the half sphere (``hequirect``, a square of half the sphere width) and that
  square is capped at ``max_sphere_width / 2``; a narrow-angle photo that would need a larger
  sphere is rendered at the cap, i.e. with less than its native resolution.
- Fitted rectangle. A wider rectangle must be lower: with its outer edge at yaw ``a`` the
  largest half height is ``atan(tan(vfov/2) * cos(a))``. Of all centred rectangles the one
  with the most pixels (the largest yaw x pitch area) is kept. For ordinary photos (up to
  about 110 degrees) that is the full width of the photo with the top and bottom trimmed to the
  height of its corners; ultra-wide photos give up some width for height instead of collapsing
  into a thin strip.
- No empty pixels, by construction. The rectangle is measured at the outer edges of its
  outermost pixels and kept ``FIT_MARGIN_PX`` sphere pixels inside the barrel on every side, so
  every sampled direction lies inside the photo and the bilinear kernel never reaches a pixel
  the photo does not cover.
- ``yaw_range`` / ``pitch_range`` are the outer edges of that rectangle in degrees, rounded
  towards the centre, so they are symmetric about zero and never wider than what was rendered.

Field of view. ``TourScene.hfov`` is the horizontal field of view. When a scene does not state
one, ``tour.default_flat_hfov`` is taken as the field of view of the photo's LONGER edge: the
assumption "this was shot with a wide-angle lens" describes the lens, and a portrait photo is
the same lens turned on its side. ``horizontal_fov`` does that conversion.

Full panoramas must be 2:1; they are scaled down to ``pano_max_width`` and cover the sphere.

Rendering runs ffmpeg with relative file names inside a working directory (drive letters would
need escaping inside filter arguments) and with bit-exact flags and metadata stripped, so the
same input always produces the same bytes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from staylens.errors import MediaError
from staylens.media.ffmpeg import run_ffmpeg
from staylens.schemas.tour import PanoData

FIT_MARGIN_PX = 2
"""Distance kept between the fitted rectangle and the edge of the photo, in sphere pixels."""

PANO_ASPECT_TOLERANCE = 0.01
"""A panorama counts as 2:1 when width / height is within this of 2 (stitchers round sizes)."""

MIN_HFOV, MAX_HFOV = 10.0, 160.0


@dataclass(frozen=True)
class FlatGeometry:
    """How a flat photo is rendered. ``source_width`` x ``source_height`` is the size the photo
    is scaled to before reprojection; ``pano`` and the ranges describe the rendered image."""

    source_width: int
    source_height: int
    hfov: float
    vfov: float
    pano: PanoData
    yaw_range: tuple[float, float]
    pitch_range: tuple[float, float]


@dataclass(frozen=True)
class PanoGeometry:
    """Output size of a full panorama and its (complete) placement on the sphere."""

    width: int
    height: int
    pano: PanoData


def horizontal_fov(width: int, height: int, long_edge_fov: float) -> float:
    """Horizontal field of view of a photo whose longer edge spans ``long_edge_fov`` degrees."""
    if width <= 0 or height <= 0:
        raise MediaError(f"image size {width}x{height} is not usable")
    if width >= height:
        return long_edge_fov
    half = math.tan(math.radians(long_edge_fov) / 2) * width / height
    return math.degrees(2 * math.atan(half))


def _limit_long_edge(width: int, height: int, long_edge: int) -> tuple[int, int]:
    longest = max(width, height)
    if longest <= long_edge:
        return width, height
    scale = long_edge / longest
    return max(1, round(width * scale)), max(1, round(height * scale))


def _floor_degrees(value: float) -> float:
    return math.floor(value * 1000) / 1000


def flat_geometry(
    width: int, height: int, hfov: float, *, long_edge: int, max_sphere_width: int
) -> FlatGeometry:
    """Geometry of a ``width`` x ``height`` photo with horizontal field of view ``hfov``."""
    if width <= 0 or height <= 0:
        raise MediaError(f"image size {width}x{height} is not usable")
    if not MIN_HFOV <= hfov <= MAX_HFOV:
        raise MediaError(f"a horizontal field of view of {hfov:g} degrees cannot be reprojected")
    if long_edge < 16 or max_sphere_width < 64:
        raise MediaError("tour.flat_long_edge / tour.pano_max_width are too small to render")

    src_w, src_h = _limit_long_edge(width, height, long_edge)
    half_h = math.radians(hfov) / 2
    sphere = 4 * round(math.pi * src_w / math.tan(half_h) / 4)  # 2*pi*f with f = (w/2)/tan
    cap = max_sphere_width - max_sphere_width % 4
    if sphere > cap:
        scale = cap / sphere
        sphere = cap
        src_w, src_h = max(1, round(src_w * scale)), max(1, round(src_h * scale))
    tan_v = math.tan(half_h) * src_h / src_w
    vfov = math.degrees(2 * math.atan(tan_v))

    px_per_rad = sphere / (2 * math.pi)
    best_area, best_half_w, best_half_h = 0, 0, 0
    max_half_w = math.floor(half_h * px_per_rad - FIT_MARGIN_PX)
    for half_w in range(1, max_half_w + 1):
        outer_yaw = (half_w + FIT_MARGIN_PX) / px_per_rad
        reach = math.atan(tan_v * math.cos(outer_yaw))
        half_height = math.floor(reach * px_per_rad - FIT_MARGIN_PX)
        area = half_w * half_height
        if half_height >= 1 and area >= best_area:
            best_area, best_half_w, best_half_h = area, half_w, half_height
    if best_area == 0:
        raise MediaError(f"a {width}x{height} photo is too small to reproject")

    degrees_per_px = 360.0 / sphere
    yaw = _floor_degrees(best_half_w * degrees_per_px)
    pitch = _floor_degrees(best_half_h * degrees_per_px)
    return FlatGeometry(
        source_width=src_w,
        source_height=src_h,
        hfov=hfov,
        vfov=vfov,
        pano=PanoData(
            full_width=sphere,
            full_height=sphere // 2,
            cropped_width=2 * best_half_w,
            cropped_height=2 * best_half_h,
            cropped_x=sphere // 2 - best_half_w,
            cropped_y=sphere // 4 - best_half_h,
        ),
        yaw_range=(-yaw, yaw),
        pitch_range=(-pitch, pitch),
    )


def pano_geometry(width: int, height: int, *, max_width: int) -> PanoGeometry:
    """Output size of a full 360 x 180 panorama; MediaError unless the image is 2:1."""
    if width <= 0 or height <= 0:
        raise MediaError(f"image size {width}x{height} is not usable")
    if abs(width / height - 2.0) > PANO_ASPECT_TOLERANCE:
        raise MediaError(
            f"a 360 panorama must be 2:1 (equirectangular), this image is {width}x{height}"
        )
    out_w = min(width, max_width)
    out_w -= out_w % 2
    if out_w < 2:
        raise MediaError(f"a {width}x{height} panorama is too small")
    out_h = out_w // 2
    return PanoGeometry(
        width=out_w,
        height=out_h,
        pano=PanoData(
            full_width=out_w,
            full_height=out_h,
            cropped_width=out_w,
            cropped_height=out_h,
            cropped_x=0,
            cropped_y=0,
        ),
    )


def render_jpeg(
    ffmpeg: str, src_name: str, out_name: str, filters: str, *, cwd: Path, quality: int
) -> None:
    """Run ``filters`` over the image ``cwd/src_name`` and write the JPEG ``cwd/out_name``.
    No metadata and bit-exact encoding: the same input always gives the same bytes."""
    args = [
        "-i", src_name,
        "-vf", filters,
        "-frames:v", "1",
        "-map_metadata", "-1",
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-pix_fmt", "yuvj420p",
        "-q:v", str(quality),
        out_name,
    ]  # fmt: skip
    run_ffmpeg(ffmpeg, args, cwd=cwd)


def render_flat(
    ffmpeg: str, geometry: FlatGeometry, src_name: str, out_name: str, *, cwd: Path, quality: int
) -> None:
    """Reproject the photo ``cwd/src_name`` into the JPEG ``cwd/out_name``."""
    pano = geometry.pano
    side = pano.full_width // 2  # the half sphere: yaw -90..90 by pitch 90..-90
    filters = [
        f"scale={geometry.source_width}:{geometry.source_height}:flags=lanczos",
        f"v360=input=flat:ih_fov={geometry.hfov:.6f}:iv_fov={geometry.vfov:.6f}"
        f":output=hequirect:w={side}:h={side}:interp=linear",
        f"crop={pano.cropped_width}:{pano.cropped_height}"
        f":{pano.cropped_x - pano.full_width // 4}:{pano.cropped_y}",
    ]
    render_jpeg(ffmpeg, src_name, out_name, ",".join(filters), cwd=cwd, quality=quality)


def render_pano(
    ffmpeg: str, geometry: PanoGeometry, src_name: str, out_name: str, *, cwd: Path, quality: int
) -> None:
    """Scale the panorama ``cwd/src_name`` into the JPEG ``cwd/out_name``."""
    scale = f"scale={geometry.width}:{geometry.height}:flags=lanczos"
    render_jpeg(ffmpeg, src_name, out_name, scale, cwd=cwd, quality=quality)
