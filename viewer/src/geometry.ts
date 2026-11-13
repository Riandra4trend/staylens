/**
 * View-limit and zoom-limit maths for scenes that cover only part of the sphere.
 *
 * Everything here is pure and works in degrees (the manifest's unit); the viewer converts at the
 * Photo Sphere Viewer boundary, which speaks radians for positions.
 *
 * A scene image fills the rectangle yaw_range x pitch_range on the sphere. The camera is a
 * perspective camera, so what it sees is not a yaw/pitch rectangle: once the camera is pitched
 * up or down, the corners on the far side reach further sideways than the centre line does. A
 * camera at pitch `p` with vertical field of view `v` and horizontal half-tangent
 * `tan(v/2) * aspect` sees yaws up to
 *
 *     reach(p) = atan( tan(v/2) * aspect / (cos|p| - tan(v/2) * sin|p|) )
 *
 * away from its own yaw (and exactly hfov/2 at p = 0). Keeping only the view centre inside
 * "range minus half the field of view" - which is what Photo Sphere Viewer's visible-range
 * plugin does - therefore lets a pitched view show a wedge of empty space at its upper or lower
 * corners. The functions below use the exact reach instead, so the whole frustum stays inside
 * the image at any pan, pitch, zoom and viewport shape. The same formula bounds the pitch:
 * the further the camera tilts, the wider the view gets in yaw, so a scene that is only just
 * wider than the view allows only a little tilt.
 */

export type Range = readonly [number, number];

/** Viewable limits of a scene in degrees; `null` means that axis is unrestricted. */
export interface ViewLimits {
  readonly yaw: Range | null;
  readonly pitch: Range | null;
}

export interface ViewPosition {
  readonly yaw: number;
  readonly pitch: number;
}

export interface ZoomLimits {
  /** Smallest vertical field of view (most zoomed in), degrees. */
  readonly minFov: number;
  /** Largest vertical field of view (most zoomed out), degrees. */
  readonly maxFov: number;
  /** Vertical field of view a scene opens with, degrees. */
  readonly defaultFov: number;
}

/** Widest vertical / horizontal field of view offered on a full sphere, degrees. */
export const FULL_SPHERE_MAX_VFOV = 90;
export const FULL_SPHERE_MAX_HFOV = 110;
/** A partial scene opens a little zoomed in, which leaves room to look around. */
export const PARTIAL_DEFAULT_FOV_RATIO = 0.8;
export const FULL_SPHERE_DEFAULT_VFOV = 65;
/** How far visitors can zoom in relative to the widest view, and its absolute bounds. */
export const ZOOM_IN_RATIO = 1 / 3;
export const MIN_FOV_FLOOR = 8;
export const MIN_FOV_CEILING = 30;
/** Kept between the view and the edge of the image, so texture filtering never shows the rim. */
export const EDGE_MARGIN_DEG = 0.05;

const RAD_PER_DEG = Math.PI / 180;

export function degToRad(degrees: number): number {
  return degrees * RAD_PER_DEG;
}

export function radToDeg(radians: number): number {
  return radians / RAD_PER_DEG;
}

export function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

/** Yaw folded into (-180, 180]. */
export function normalizeYaw(yaw: number): number {
  const folded = ((((yaw + 180) % 360) + 360) % 360) - 180;
  return folded === -180 ? 180 : folded;
}

/** Horizontal field of view of a viewport `aspect` (width / height) wide. */
export function horizontalFov(vFov: number, aspect: number): number {
  return radToDeg(2 * Math.atan(Math.tan(degToRad(vFov) / 2) * aspect));
}

export function verticalFov(hFov: number, aspect: number): number {
  return radToDeg(2 * Math.atan(Math.tan(degToRad(hFov) / 2) / aspect));
}

/**
 * Largest yaw distance between the view centre and anything the camera sees, in degrees.
 * Infinity when the view contains a pole (it then sees every yaw).
 */
export function yawReach(pitch: number, vFov: number, aspect: number): number {
  const tanV = Math.tan(degToRad(vFov) / 2);
  const tilt = degToRad(Math.abs(pitch));
  const forward = Math.cos(tilt) - tanV * Math.sin(tilt);
  if (forward <= 1e-9) {
    return Number.POSITIVE_INFINITY;
  }
  return radToDeg(Math.atan((tanV * aspect) / forward));
}

/** The manifest's ranges, pulled in by a hair so the rim of the image is never on screen. */
export function limitsFromRanges(
  yawRange: Range | null,
  pitchRange: Range | null,
  margin: number = EDGE_MARGIN_DEG,
): ViewLimits {
  const shrink = (range: Range | null): Range | null => {
    if (range === null) {
      return null;
    }
    const [min, max] = range;
    return max - min > 4 * margin ? [min + margin, max - margin] : [min, max];
  };
  return { yaw: shrink(yawRange), pitch: shrink(pitchRange) };
}

/**
 * Pitches of the view centre at which the view fits between the pitch limits, or null when
 * the view is too tall for them.
 *
 * Towards a limit on the camera's side of the horizon the centre of the view's edge is its
 * extreme point, so the centre stays half a field of view away. A limit beyond the horizon
 * (a scene that lies entirely above or below it) is reached by the corners first; there the
 * edge centre must stay asin(sin(limit) * sqrt(1 + (aspect * sin(v/2))^2)) from the horizon.
 */
function pitchSpan(range: Range | null, vFov: number, aspect: number): Range | null {
  if (range === null) {
    return [-90, 90];
  }
  const half = vFov / 2;
  const stretch = Math.hypot(1, aspect * Math.sin(degToRad(half)));
  const beyondHorizon = (limit: number): number => {
    const sine = Math.sin(degToRad(limit)) * stretch;
    return sine > 1 ? Number.POSITIVE_INFINITY : half + radToDeg(Math.asin(sine));
  };
  const [min, max] = range;
  const low = min <= 0 ? min + half : beyondHorizon(min);
  const high = max >= 0 ? max - half : -beyondHorizon(-max);
  return low <= high ? [low, high] : null;
}

/**
 * Largest |pitch| at which the view spans at most `width` degrees of yaw; null when it is
 * wider than that even at the horizon. Solves reach(p) = width / 2 with the identity
 * cos(p) - tan(v/2) * sin(p) = cos(p + v/2) / cos(v/2).
 */
export function maxPitchForWidth(width: number, vFov: number, aspect: number): number | null {
  const half = degToRad(vFov) / 2;
  const ratio = width >= 180 ? 0 : (Math.tan(half) * aspect) / Math.tan(degToRad(width) / 2);
  if (ratio > 1) {
    return null;
  }
  return radToDeg(Math.acos(ratio * Math.cos(half)) - half);
}

/**
 * The position closest to `view` at which the whole view lies inside `limits`. When the view is
 * larger than the limits on an axis (only possible beyond `maxVerticalFov`), that axis is
 * centred.
 */
export function clampView(
  view: ViewPosition,
  vFov: number,
  aspect: number,
  limits: ViewLimits,
): ViewPosition {
  const middle = limits.pitch === null ? 0 : (limits.pitch[0] + limits.pitch[1]) / 2;
  let [low, high] = pitchSpan(limits.pitch, vFov, aspect) ?? [middle, middle];
  const yaw = normalizeYaw(view.yaw);
  if (limits.yaw === null) {
    return { yaw, pitch: clamp(view.pitch, low, high) };
  }
  const [min, max] = limits.yaw;
  const level = clamp(0, low, high);
  const tilt = maxPitchForWidth(max - min, vFov, aspect);
  if (tilt === null || Math.abs(level) > tilt) {
    // Too wide for the scene at every allowed pitch: stay where the view is narrowest.
    low = level;
    high = level;
  } else {
    low = Math.max(low, -tilt);
    high = Math.min(high, tilt);
  }
  const pitch = clamp(view.pitch, low, high);
  const reach = yawReach(pitch, vFov, aspect);
  if (max - min <= 2 * reach) {
    return { yaw: (min + max) / 2, pitch };
  }
  return { yaw: clamp(yaw, min + reach, max - reach), pitch };
}

function fits(vFov: number, aspect: number, limits: ViewLimits): boolean {
  const span = pitchSpan(limits.pitch, vFov, aspect);
  if (span === null) {
    return false;
  }
  if (limits.yaw === null) {
    return true;
  }
  // The pitch closest to the horizon is where the view is narrowest in yaw.
  const level = clamp(0, span[0], span[1]);
  return 2 * yawReach(level, vFov, aspect) <= limits.yaw[1] - limits.yaw[0];
}

/**
 * Largest vertical field of view (at most `cap`) at which some view still lies entirely inside
 * `limits` for a viewport of the given aspect.
 */
export function maxVerticalFov(limits: ViewLimits, aspect: number, cap: number): number {
  if (fits(cap, aspect, limits)) {
    return cap;
  }
  let low = 0;
  let high = cap;
  for (let step = 0; step < 50; step += 1) {
    const mid = (low + high) / 2;
    if (fits(mid, aspect, limits)) {
      low = mid;
    } else {
      high = mid;
    }
  }
  return low;
}

/** Zoom range and opening zoom of a scene for a viewport `aspect` (width / height). */
export function zoomLimits(limits: ViewLimits, aspect: number): ZoomLimits {
  const partial = limits.yaw !== null || limits.pitch !== null;
  const cap = Math.min(FULL_SPHERE_MAX_VFOV, verticalFov(FULL_SPHERE_MAX_HFOV, aspect));
  const maxFov = maxVerticalFov(limits, aspect, cap);
  const minFov = Math.min(
    clamp(maxFov * ZOOM_IN_RATIO, MIN_FOV_FLOOR, MIN_FOV_CEILING),
    maxFov / 2,
  );
  const wanted = partial ? maxFov * PARTIAL_DEFAULT_FOV_RATIO : FULL_SPHERE_DEFAULT_VFOV;
  return { minFov, maxFov, defaultFov: clamp(wanted, minFov, maxFov) };
}

/** Photo Sphere Viewer's zoom level (0 = `maxFov`, 100 = `minFov`) for a field of view. */
export function fovToZoomLevel(fov: number, limits: Pick<ZoomLimits, 'minFov' | 'maxFov'>): number {
  const span = limits.maxFov - limits.minFov;
  if (span <= 0) {
    return 0;
  }
  return clamp(((limits.maxFov - fov) / span) * 100, 0, 100);
}

export function zoomLevelToFov(
  level: number,
  limits: Pick<ZoomLimits, 'minFov' | 'maxFov'>,
): number {
  return limits.maxFov + (clamp(level, 0, 100) / 100) * (limits.minFov - limits.maxFov);
}

/** Half extents of the yaw/pitch box that the view centre may move in, around `centre`. */
export interface LookRoom {
  readonly centre: ViewPosition;
  readonly yaw: number;
  readonly pitch: number;
}

/**
 * How far the view centre can travel at this zoom: the basis for the idle look-around.
 * `yaw` is the room at the centre pitch (it shrinks towards the top and bottom); an axis
 * without limits has unlimited room, reported as Infinity.
 */
export function lookRoom(vFov: number, aspect: number, limits: ViewLimits): LookRoom {
  const span = pitchSpan(limits.pitch, vFov, aspect);
  const centre = clampView(
    {
      yaw: limits.yaw === null ? 0 : (limits.yaw[0] + limits.yaw[1]) / 2,
      pitch: limits.pitch === null || span === null ? 0 : (span[0] + span[1]) / 2,
    },
    vFov,
    aspect,
    limits,
  );
  let pitch = Number.POSITIVE_INFINITY;
  if (limits.pitch !== null) {
    pitch = span === null ? 0 : (span[1] - span[0]) / 2;
  }
  let yaw = Number.POSITIVE_INFINITY;
  if (limits.yaw !== null) {
    const half = (limits.yaw[1] - limits.yaw[0]) / 2;
    yaw = Math.max(0, half - yawReach(centre.pitch, vFov, aspect));
  }
  return { centre, yaw, pitch };
}

export type LinkSide = 'visible' | 'left' | 'right';

/**
 * Where a point of the scene is relative to the current view: on screen, or off to the left
 * or right (the shorter way round). `inset` (0..1) shrinks the "on screen" area, so a marker
 * cut off by the edge counts as off screen.
 */
export function sideOfView(
  view: ViewPosition,
  target: ViewPosition,
  vFov: number,
  aspect: number,
  inset = 0.85,
): LinkSide {
  const turn = normalizeYaw(target.yaw - view.yaw);
  const tilt = degToRad(view.pitch);
  const up = degToRad(target.pitch);
  const side = degToRad(turn);
  // Direction of the target in camera space (x right, y up, z forward).
  const x = Math.cos(up) * Math.sin(side);
  const horizontal = Math.cos(up) * Math.cos(side);
  const y = Math.sin(up) * Math.cos(tilt) - horizontal * Math.sin(tilt);
  const z = Math.sin(up) * Math.sin(tilt) + horizontal * Math.cos(tilt);
  const tanV = Math.tan(degToRad(vFov) / 2) * inset;
  const tanH = tanV * aspect;
  if (z > 0 && Math.abs(x / z) <= tanH && Math.abs(y / z) <= tanV) {
    return 'visible';
  }
  return turn >= 0 ? 'right' : 'left';
}
