"""Look-around camera paths: how far a virtual camera may turn inside one ordinary photo, and
how it turns inside a full 360 sphere made from one.

Geometry
--------
A photo is the image a pinhole camera drew on a flat plane one unit in front of it. A point
of the photo therefore sits at ``(x, y, 1)`` with ``|x| <= X = tan(photo_h_fov / 2)`` and
``|y| <= Y = tan(photo_v_fov / 2)``. The field of view is an assumption, not a measurement
(listing photos carry no lens data): the photo's *long* edge is given ``assumed_hfov``, so a
portrait photo is treated as the same lens turned on its side, and the short edge follows from
square pixels, ``tan(short / 2) = tan(long / 2) * short_px / long_px``.

The virtual camera stands at the same point and looks through a narrower window with half
extents ``(tx, ty)`` in the same tangent units. Turning it by ``yaw`` (to the right, about the
vertical axis) and ``pitch`` (upwards, about the camera's own horizontal axis) sends the ray of
a window corner ``(cx, cy, 1)`` to ``R_yaw * R_pitch * (cx, cy, 1) = (x, y, z)``, which meets
the photo plane at ``(x / z, y / z)``. That mapping is a homography, so the window lands on the
photo as a convex quadrilateral and the whole window shows photo content exactly when its four
corners do: ``|x / z| <= X * (1 - margin)`` and ``|y / z| <= Y * (1 - margin)`` with ``z > 0``.
This is the model ffmpeg's ``v360=input=flat:output=flat`` implements (checked against rendered
frames); whatever lies outside the photo it paints as a flat block of colour, hence the margin.

For a pure pan the leading corners give two limits. With ``a = atan(tx)`` they land at
``u = tan(yaw + a)`` (the window reaches the photo's side edge) and
``v = ty * cos(a) / cos(yaw + a)`` (the leading edge grows taller the further it turns, the
keystone effect, until it reaches the top and bottom edges). So

    yaw_max = min(atan(X') - a, acos(ty * cos(a) / Y') - a)

with ``X'``, ``Y'`` the margin-reduced extents. A tilt is the same with the axes swapped.

Choosing the window
-------------------
``view_hfov`` describes the window of a 16:9 output. Other output shapes keep the same
diagonal, i.e. the same lens with a different crop, so a 9:16 window is 62 degrees tall rather
than 62 degrees wide. A window that does not fit the photo is narrowed until it does; this is
what a 9:16 output from a landscape photo needs.

A wide window shows more of the room but leaves less room to turn. For pans and tilts the
window is therefore kept as wide as possible while the sweep still spans ``TARGET_SWEEP`` of
the window's own field of view, and is narrowed for that by at most ``ZOOM_FLOOR``. The sweep
is centred on the photo and capped at ``MAX_SWEEP`` of the window (content crossing about half
the frame during one shot is as fast as a calm film gets). When even the narrowed window can
sweep less than ``MIN_SWEEP`` of itself the turn would read as a twitch, and the shot degrades
to a gentle push-in. Pushes zoom between two windows on the photo's centre; the focal length
is interpolated geometrically so the zoom speed looks constant.

Spheres
-------
A 360 x 180 degree equirectangular sphere has content in every direction, so nothing limits
the turn. The window is the nominal one for the output shape, the camera starts centred on the
real photo (``photo_yaw``, ``photo_pitch``) and turns horizontally by a fixed sweep: the room
is revealed around the photo instead of a crop sliding across it. Every motion becomes such a
turn; the requested one only picks the direction (``sphere_turn``). Tilting would mostly show
generated ceiling or floor, and a zoom inside a sphere is just a crop.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from staylens.schemas.media import Motion

SAFETY_MARGIN = 0.02  # share of the photo's half extent kept clear on every side
ZOOM_FLOOR = 0.75  # a window is narrowed to no less than this share of its nominal size
TARGET_SWEEP = 0.30  # sweep, as a share of the window's field of view, worth narrowing for
MAX_SWEEP = 0.45  # comfort cap on the sweep, same unit
MIN_SWEEP = 0.12  # below this a turn degrades to a push-in
PUSH_WIDE = 1.25  # a push starts this much wider than the nominal window when the photo allows
PUSH_RATIO = 1.25  # focal-length ratio of a requested push or pull
GENTLE_PUSH_RATIO = 1.12  # ... of the push a turn degrades to
REFERENCE_ASPECT = (16, 9)  # the output shape view_hfov is quoted for

_BISECTION_STEPS = 40

SPHERE_H_FOV, SPHERE_V_FOV = 360.0, 180.0  # what a sphere path records as its "photo" extents


@dataclass(frozen=True)
class CameraPose:
    """Angles in degrees; yaw grows to the right, pitch upwards."""

    yaw: float
    pitch: float
    h_fov: float
    v_fov: float

    @property
    def d_fov(self) -> float:
        """Diagonal field of view: one number that fixes both others for a given frame shape."""
        return _fov(math.hypot(_half_tan(self.h_fov), _half_tan(self.v_fov)))


@dataclass(frozen=True)
class CameraPath:
    motion: Motion  # what the camera does; differs from ``requested`` after a degrade
    requested: Motion
    start: CameraPose
    end: CameraPose
    photo_h_fov: float
    photo_v_fov: float

    @property
    def degraded(self) -> bool:
        return self.motion != self.requested

    def pose_at(self, t: float) -> CameraPose:
        """Pose at ``t`` in [0, 1]: angles move linearly, the focal length geometrically."""
        t = min(1.0, max(0.0, t))
        tx0, tx1 = _half_tan(self.start.h_fov), _half_tan(self.end.h_fov)
        ty0, ty1 = _half_tan(self.start.v_fov), _half_tan(self.end.v_fov)
        return CameraPose(
            yaw=self.start.yaw + (self.end.yaw - self.start.yaw) * t,
            pitch=self.start.pitch + (self.end.pitch - self.start.pitch) * t,
            h_fov=_fov(tx0 * (tx1 / tx0) ** t),
            v_fov=_fov(ty0 * (ty1 / ty0) ** t),
        )


def _half_tan(fov_deg: float) -> float:
    return math.tan(math.radians(fov_deg) / 2.0)


def _fov(half_tan: float) -> float:
    return math.degrees(2.0 * math.atan(half_tan))


def photo_fov(width: int, height: int, assumed_hfov: float) -> tuple[float, float]:
    """(horizontal, vertical) field of view of a photo whose long edge spans ``assumed_hfov``."""
    if width <= 0 or height <= 0:
        raise ValueError("photo size must be positive")
    long_tan = _half_tan(assumed_hfov)
    if width >= height:
        return assumed_hfov, _fov(long_tan * height / width)
    return _fov(long_tan * width / height), assumed_hfov


def view_half_extents(out_width: int, out_height: int, view_hfov: float) -> tuple[float, float]:
    """Tangent half extents of the nominal window for an output shape: the diagonal of a 16:9
    window ``view_hfov`` wide, split by the output's own aspect ratio."""
    if out_width <= 0 or out_height <= 0:
        raise ValueError("output size must be positive")
    ref_w, ref_h = REFERENCE_ASPECT
    diagonal = _half_tan(view_hfov) * math.hypot(ref_w, ref_h) / ref_w
    length = math.hypot(out_width, out_height)
    return diagonal * out_width / length, diagonal * out_height / length


def view_corners(
    pose: CameraPose, photo_h_fov: float, photo_v_fov: float
) -> list[tuple[float, float]]:
    """Where the four window corners land on the photo, in units of its half extents:
    (-1, -1) is the top-left corner of the photo, (1, 1) the bottom-right. A corner that looks
    past the photo plane is reported at infinity."""
    tx, ty = _half_tan(pose.h_fov), _half_tan(pose.v_fov)
    photo_x, photo_y = _half_tan(photo_h_fov), _half_tan(photo_v_fov)
    yaw, pitch = math.radians(pose.yaw), math.radians(pose.pitch)
    corners: list[tuple[float, float]] = []
    for cx, cy in ((-tx, -ty), (tx, -ty), (tx, ty), (-tx, ty)):
        # image y points down, so pitching up moves the ray towards negative y
        y = cy * math.cos(pitch) - math.sin(pitch)
        depth = cy * math.sin(pitch) + math.cos(pitch)
        x = cx * math.cos(yaw) + depth * math.sin(yaw)
        z = -cx * math.sin(yaw) + depth * math.cos(yaw)
        if z <= 1e-9:
            corners.append((math.copysign(math.inf, x), math.copysign(math.inf, y)))
        else:
            corners.append((x / z / photo_x, y / z / photo_y))
    return corners


def view_inside(
    pose: CameraPose, photo_h_fov: float, photo_v_fov: float, margin: float = SAFETY_MARGIN
) -> bool:
    """True when the whole window shows photo content, ``margin`` clear of every edge."""
    # the ends of a planned path sit exactly on the limit; rounding must not push them over
    limit = 1.0 - margin + 1e-9
    return all(
        abs(u) <= limit and abs(v) <= limit for u, v in view_corners(pose, photo_h_fov, photo_v_fov)
    )


def _max_turn(along: float, across: float, room_along: float, room_across: float) -> float:
    """Largest rotation (radians) of a window with half extents ``along`` (in the direction of
    the turn) and ``across`` inside a photo with half extents ``room_along`` / ``room_across``:
    the closed form from the module docstring. 0 when the window does not fit at all."""
    if along > room_along or across > room_across:
        return 0.0
    edge = math.atan(along)
    reach = math.atan(room_along) - edge
    keystone = math.acos(min(1.0, across * math.cos(edge) / room_across)) - edge
    return max(0.0, min(reach, keystone))


def plan_camera_path(
    photo_width: int,
    photo_height: int,
    out_width: int,
    out_height: int,
    motion: Motion,
    *,
    assumed_hfov: float,
    view_hfov: float,
    margin: float = SAFETY_MARGIN,
) -> CameraPath:
    """The camera path for one shot: as much of ``motion`` as the photo has room for, with the
    whole window inside the margin-reduced photo for every pose on the path."""
    if not 0.0 <= margin < 0.5:
        raise ValueError("margin must be in [0, 0.5)")
    photo_h, photo_v = photo_fov(photo_width, photo_height, assumed_hfov)
    room_x = _half_tan(photo_h) * (1.0 - margin)
    room_y = _half_tan(photo_v) * (1.0 - margin)
    nominal_x, nominal_y = view_half_extents(out_width, out_height, view_hfov)
    widest = min(room_x / nominal_x, room_y / nominal_y)  # scale of the largest window that fits

    def pose(scale: float, yaw: float = 0.0, pitch: float = 0.0) -> CameraPose:
        return CameraPose(yaw, pitch, _fov(nominal_x * scale), _fov(nominal_y * scale))

    def path(actual: Motion, start: CameraPose, end: CameraPose) -> CameraPath:
        return CameraPath(actual, motion, start, end, photo_h, photo_v)

    def push(ratio: float, *, outwards: bool) -> CameraPath:
        wide = min(widest, PUSH_WIDE)
        near, far = pose(wide / ratio), pose(wide)
        return path("pull_out", near, far) if outwards else path("push_in", far, near)

    if motion in ("push_in", "pull_out"):
        return push(PUSH_RATIO, outwards=motion == "pull_out")

    horizontal = motion in ("pan_right", "pan_left")

    def sweep_share(scale: float) -> tuple[float, float]:
        """(full sweep in radians, the same as a share of the window's field of view)."""
        tx, ty = nominal_x * scale, nominal_y * scale
        if horizontal:
            turn, window = _max_turn(tx, ty, room_x, room_y), 2.0 * math.atan(tx)
        else:
            turn, window = _max_turn(ty, tx, room_y, room_x), 2.0 * math.atan(ty)
        return 2.0 * turn, 2.0 * turn / window

    scale = min(1.0, widest)
    floor = min(scale, ZOOM_FLOOR)
    if sweep_share(scale)[1] < TARGET_SWEEP and floor < scale:
        if sweep_share(floor)[1] <= TARGET_SWEEP:
            scale = floor
        else:
            # the share falls as the window widens: bisect for the widest one that reaches it
            low, high = floor, scale
            for _ in range(_BISECTION_STEPS):
                mid = (low + high) / 2.0
                if sweep_share(mid)[1] >= TARGET_SWEEP:
                    low = mid
                else:
                    high = mid
            scale = low
    sweep, share = sweep_share(scale)
    if share < MIN_SWEEP:
        return push(GENTLE_PUSH_RATIO, outwards=False)
    half = math.degrees(sweep * min(1.0, MAX_SWEEP / share)) / 2.0
    if motion == "pan_right":
        return path(motion, pose(scale, yaw=-half), pose(scale, yaw=half))
    if motion == "pan_left":
        return path(motion, pose(scale, yaw=half), pose(scale, yaw=-half))
    if motion == "tilt_up":
        return path(motion, pose(scale, pitch=-half), pose(scale, pitch=half))
    return path(motion, pose(scale, pitch=half), pose(scale, pitch=-half))


def sphere_turn(motion: Motion) -> int:
    """Direction of the turn a sphere shot makes for ``motion``: +1 to the right, -1 to the
    left. Motions that move forwards or upwards turn right, their opposites left, so a
    storyboard's alternating motions still alternate."""
    return 1 if motion in ("pan_right", "push_in", "tilt_up") else -1


def plan_sphere_path(
    out_width: int,
    out_height: int,
    motion: Motion,
    *,
    photo_yaw: float,
    photo_pitch: float,
    view_hfov: float,
    sweep_deg: float,
) -> CameraPath:
    """The camera path for one shot rendered from a sphere: the nominal window starts on the
    photo's centre and turns ``sweep_deg`` in the direction ``sphere_turn`` picks. The end yaw
    is not wrapped into [-180, 180]; whoever drives the renderer does that."""
    tx, ty = view_half_extents(out_width, out_height, view_hfov)
    direction = sphere_turn(motion)
    start = CameraPose(photo_yaw, photo_pitch, _fov(tx), _fov(ty))
    end = CameraPose(photo_yaw + direction * sweep_deg, photo_pitch, start.h_fov, start.v_fov)
    actual: Motion = "pan_right" if direction > 0 else "pan_left"
    return CameraPath(actual, motion, start, end, SPHERE_H_FOV, SPHERE_V_FOV)
