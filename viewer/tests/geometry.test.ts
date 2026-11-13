import { describe, expect, it } from 'vitest';

import {
  clampView,
  degToRad,
  fovToZoomLevel,
  horizontalFov,
  limitsFromRanges,
  lookRoom,
  maxPitchForWidth,
  maxVerticalFov,
  normalizeYaw,
  radToDeg,
  sideOfView,
  verticalFov,
  yawReach,
  zoomLevelToFov,
  zoomLimits,
  type ViewLimits,
  type ViewPosition,
} from '../src/geometry';

/** A 3:2 photo with a 90 degree horizontal field of view, as the site builder emits it. */
const PHOTO: ViewLimits = { yaw: [-44.8, 44.8], pitch: [-25.1, 25.1] };
const FULL: ViewLimits = { yaw: null, pitch: null };
const DESKTOP = 1366 / 700;
const PHONE = 390 / 730;

/**
 * Yaw and pitch of what the camera sees at normalised screen position (sx, sy) in -1..1,
 * computed independently of the code under test by rotating the screen ray.
 */
function rayDirection(
  view: ViewPosition,
  vFov: number,
  aspect: number,
  sx: number,
  sy: number,
): ViewPosition {
  const tanV = Math.tan(degToRad(vFov) / 2);
  const x = sx * tanV * aspect;
  const y = sy * tanV;
  const tilt = degToRad(view.pitch);
  const forward = Math.cos(tilt) - y * Math.sin(tilt);
  const up = Math.sin(tilt) + y * Math.cos(tilt);
  return {
    yaw: view.yaw + radToDeg(Math.atan2(x, forward)),
    pitch: radToDeg(Math.atan2(up, Math.hypot(x, forward))),
  };
}

function borderDirections(view: ViewPosition, vFov: number, aspect: number): ViewPosition[] {
  const points: ViewPosition[] = [];
  for (let step = -10; step <= 10; step += 1) {
    const t = step / 10;
    points.push(
      rayDirection(view, vFov, aspect, t, 1),
      rayDirection(view, vFov, aspect, t, -1),
      rayDirection(view, vFov, aspect, 1, t),
      rayDirection(view, vFov, aspect, -1, t),
    );
  }
  return points;
}

function expectInside(points: ViewPosition[], limits: ViewLimits): void {
  const slack = 1e-6;
  for (const point of points) {
    if (limits.yaw !== null) {
      expect(point.yaw).toBeGreaterThanOrEqual(limits.yaw[0] - slack);
      expect(point.yaw).toBeLessThanOrEqual(limits.yaw[1] + slack);
    }
    if (limits.pitch !== null) {
      expect(point.pitch).toBeGreaterThanOrEqual(limits.pitch[0] - slack);
      expect(point.pitch).toBeLessThanOrEqual(limits.pitch[1] + slack);
    }
  }
}

describe('angle conversion', () => {
  it('converts between degrees and radians', () => {
    expect(degToRad(180)).toBeCloseTo(Math.PI, 12);
    expect(degToRad(-90)).toBeCloseTo(-Math.PI / 2, 12);
    expect(radToDeg(Math.PI / 4)).toBeCloseTo(45, 12);
    expect(radToDeg(degToRad(33.3))).toBeCloseTo(33.3, 12);
  });

  it('folds yaw into (-180, 180]', () => {
    expect(normalizeYaw(190)).toBeCloseTo(-170, 12);
    expect(normalizeYaw(-190)).toBeCloseTo(170, 12);
    expect(normalizeYaw(360)).toBeCloseTo(0, 12);
    expect(normalizeYaw(180)).toBe(180);
    expect(normalizeYaw(-180)).toBe(180);
    expect(normalizeYaw(725)).toBeCloseTo(5, 12);
  });

  it('relates the vertical and horizontal field of view through the aspect ratio', () => {
    expect(horizontalFov(60, 1)).toBeCloseTo(60, 12);
    expect(horizontalFov(60, 16 / 9)).toBeCloseTo(91.49, 2);
    expect(verticalFov(horizontalFov(47, 0.53), 0.53)).toBeCloseTo(47, 10);
  });
});

describe('yawReach', () => {
  it('is half the horizontal field of view for a level camera', () => {
    expect(yawReach(0, 40, DESKTOP)).toBeCloseTo(horizontalFov(40, DESKTOP) / 2, 10);
  });

  it('grows when the camera is pitched, equally up and down', () => {
    const level = yawReach(0, 30, DESKTOP);
    const pitched = yawReach(10, 30, DESKTOP);
    expect(pitched).toBeGreaterThan(level + 1);
    expect(yawReach(-10, 30, DESKTOP)).toBeCloseTo(pitched, 12);
  });

  it('matches the yaw of the far corner of the view', () => {
    const corner = rayDirection({ yaw: 0, pitch: 12 }, 30, DESKTOP, 1, 1);
    expect(yawReach(12, 30, DESKTOP)).toBeCloseTo(corner.yaw, 9);
  });

  it('is unbounded once the view contains a pole', () => {
    expect(yawReach(80, 30, 1)).toBe(Number.POSITIVE_INFINITY);
  });
});

describe('clampView', () => {
  it('leaves a view alone that already lies inside the scene', () => {
    const view = { yaw: 3, pitch: -2 };
    expect(clampView(view, 20, DESKTOP, PHOTO)).toEqual(view);
  });

  it('never restricts a full sphere', () => {
    expect(clampView({ yaw: 200, pitch: 80 }, 60, DESKTOP, FULL)).toEqual({
      yaw: -160,
      pitch: 80,
    });
  });

  it('stops at both yaw extremes with the edge of the view on the edge of the scene', () => {
    const vFov = 30;
    const right = clampView({ yaw: 170, pitch: 0 }, vFov, DESKTOP, PHOTO);
    const left = clampView({ yaw: -170, pitch: 0 }, vFov, DESKTOP, PHOTO);
    const half = horizontalFov(vFov, DESKTOP) / 2;
    expect(right.yaw).toBeCloseTo(44.8 - half, 9);
    expect(left.yaw).toBeCloseTo(-44.8 + half, 9);
    expect(right.pitch).toBe(0);
  });

  it('pulls the yaw in further when the view is pitched towards a corner', () => {
    const level = clampView({ yaw: 90, pitch: 0 }, 30, DESKTOP, PHOTO);
    const pitched = clampView({ yaw: 90, pitch: 90 }, 30, DESKTOP, PHOTO);
    expect(pitched.pitch).toBeCloseTo(25.1 - 15, 9);
    expect(pitched.yaw).toBeLessThan(level.yaw - 1);
  });

  it('keeps every edge of the view inside the scene at any pan, zoom and viewport', () => {
    const wanted: ViewPosition[] = [];
    for (const yaw of [-180, -60, -20, 0, 7, 44, 120]) {
      for (const pitch of [-90, -30, -8, 0, 11, 26, 75]) {
        wanted.push({ yaw, pitch });
      }
    }
    for (const aspect of [PHONE, 1, DESKTOP, 2.4]) {
      const widest = maxVerticalFov(PHOTO, aspect, 90);
      for (const vFov of [widest, widest * 0.8, widest * 0.5, 8]) {
        for (const view of wanted) {
          const held = clampView(view, vFov, aspect, PHOTO);
          expectInside(borderDirections(held, vFov, aspect), PHOTO);
        }
      }
    }
  });

  it('holds the view inside a scene that is not centred on the horizon', () => {
    const offCentre: ViewLimits = { yaw: [10, 80], pitch: [5, 50] };
    const vFov = maxVerticalFov(offCentre, DESKTOP, 90) * 0.7;
    for (const view of [
      { yaw: -100, pitch: -40 },
      { yaw: 200, pitch: 89 },
      { yaw: 45, pitch: 30 },
    ]) {
      const held = clampView(view, vFov, DESKTOP, offCentre);
      expectInside(borderDirections(held, vFov, DESKTOP), offCentre);
    }
  });

  it('centres an axis on which the view is larger than the scene', () => {
    const held = clampView({ yaw: 30, pitch: 20 }, 80, DESKTOP, PHOTO);
    expect(held).toEqual({ yaw: 0, pitch: 0 });
  });

  it('allows less tilt the closer the view is to the width of the scene', () => {
    // On a very wide viewport the picture is only just wider than the view.
    const aspect = 3;
    const vFov = maxVerticalFov(PHOTO, aspect, 90) * 0.97;
    const held = clampView({ yaw: 0, pitch: 25 }, vFov, aspect, PHOTO);
    expect(held.pitch).toBeGreaterThan(0.5);
    expect(held.pitch).toBeLessThan((50.2 - vFov) / 2 - 1);
    expect(maxPitchForWidth(89.6, vFov, aspect)).toBeCloseTo(held.pitch, 9);
    expectInside(borderDirections(held, vFov, aspect), PHOTO);
  });

  it('limits only the pitch of a cylindrical panorama', () => {
    const strip: ViewLimits = { yaw: null, pitch: [-30, 30] };
    expect(clampView({ yaw: 170, pitch: 80 }, 40, DESKTOP, strip)).toEqual({
      yaw: 170,
      pitch: 10,
    });
  });
});

describe('zoom limits', () => {
  it('lets a landscape viewport zoom out until the picture height is filled', () => {
    // 2 * 25.1 = 50.2 vertical; that is 85.1 horizontal on this viewport, inside 89.6.
    expect(maxVerticalFov(PHOTO, DESKTOP, 90)).toBeCloseTo(50.2, 6);
  });

  it('lets a viewport wider than the picture zoom out only until the width is filled', () => {
    const aspect = 3;
    const widest = maxVerticalFov(PHOTO, aspect, 90);
    expect(horizontalFov(widest, aspect)).toBeCloseTo(89.6, 4);
    expect(widest).toBeLessThan(50.2);
  });

  it('shows a narrow slice of the picture on a portrait phone', () => {
    const widest = maxVerticalFov(PHOTO, PHONE, 90);
    expect(widest).toBeCloseTo(50.2, 6);
    expect(horizontalFov(widest, PHONE)).toBeLessThan(30);
  });

  it('has room for exactly one view at the widest zoom and none beyond it', () => {
    for (const aspect of [PHONE, 1, DESKTOP, 3]) {
      const widest = maxVerticalFov(PHOTO, aspect, 90);
      const held = clampView({ yaw: 20, pitch: 9 }, widest, aspect, PHOTO);
      expectInside(borderDirections(held, widest, aspect), PHOTO);
      const beyond = borderDirections(
        clampView({ yaw: 0, pitch: 0 }, widest + 0.5, aspect, PHOTO),
        widest + 0.5,
        aspect,
      );
      const escaped = beyond.some(
        (point) => Math.abs(point.yaw) > 44.8 + 1e-6 || Math.abs(point.pitch) > 25.1 + 1e-6,
      );
      expect(escaped).toBe(true);
    }
  });

  it('caps a full sphere by viewport shape rather than by the picture', () => {
    const desktop = zoomLimits(FULL, DESKTOP);
    expect(horizontalFov(desktop.maxFov, DESKTOP)).toBeCloseTo(110, 6);
    const phone = zoomLimits(FULL, PHONE);
    expect(phone.maxFov).toBe(90);
    expect(phone.defaultFov).toBe(65);
  });

  it('opens a photo slightly zoomed in and keeps min below default below max', () => {
    for (const aspect of [PHONE, DESKTOP]) {
      const range = zoomLimits(PHOTO, aspect);
      expect(range.maxFov).toBeCloseTo(50.2, 6);
      expect(range.defaultFov).toBeCloseTo(range.maxFov * 0.8, 9);
      expect(range.minFov).toBeLessThan(range.defaultFov);
      expect(range.minFov).toBeCloseTo(range.maxFov / 3, 9);
    }
  });

  it('keeps a usable zoom range for a very small scene', () => {
    const tiny: ViewLimits = { yaw: [-6, 6], pitch: [-4, 4] };
    const range = zoomLimits(tiny, DESKTOP);
    expect(range.maxFov).toBeLessThanOrEqual(8);
    expect(range.minFov).toBeCloseTo(range.maxFov / 2, 9);
    expect(range.minFov).toBeGreaterThan(0);
  });

  it('changes the limit when the window changes shape', () => {
    const wide = maxVerticalFov(PHOTO, 3, 90);
    const tall = maxVerticalFov(PHOTO, PHONE, 90);
    expect(tall).toBeGreaterThan(wide + 10);
  });

  it('maps fields of view to zoom levels and back', () => {
    const range = { minFov: 20, maxFov: 60 };
    expect(fovToZoomLevel(60, range)).toBe(0);
    expect(fovToZoomLevel(20, range)).toBe(100);
    expect(fovToZoomLevel(50, range)).toBeCloseTo(25, 12);
    expect(fovToZoomLevel(75, range)).toBe(0);
    expect(zoomLevelToFov(25, range)).toBeCloseTo(50, 12);
    expect(zoomLevelToFov(140, range)).toBe(20);
    expect(fovToZoomLevel(30, { minFov: 30, maxFov: 30 })).toBe(0);
  });
});

describe('limitsFromRanges', () => {
  it('pulls partial ranges in by the margin and keeps a full sphere unrestricted', () => {
    const limits = limitsFromRanges([-44.832, 44.832], [-25.161, 25.161], 0.05);
    expect(limits.yaw?.[0]).toBeCloseTo(-44.782, 9);
    expect(limits.yaw?.[1]).toBeCloseTo(44.782, 9);
    expect(limits.pitch?.[0]).toBeCloseTo(-25.111, 9);
    expect(limits.pitch?.[1]).toBeCloseTo(25.111, 9);
    expect(limitsFromRanges(null, null)).toEqual(FULL);
  });

  it('does not invert a range that is narrower than the margins', () => {
    expect(limitsFromRanges([-0.05, 0.05], null, 0.05).yaw).toEqual([-0.05, 0.05]);
  });
});

describe('lookRoom', () => {
  it('reports how far the view centre can travel at the current zoom', () => {
    const room = lookRoom(40, DESKTOP, PHOTO);
    expect(room.centre).toEqual({ yaw: 0, pitch: 0 });
    expect(room.pitch).toBeCloseTo(25.1 - 20, 9);
    expect(room.yaw).toBeCloseTo(44.8 - horizontalFov(40, DESKTOP) / 2, 9);
  });

  it('has no room at the widest zoom and unlimited yaw room on a full sphere', () => {
    const widest = maxVerticalFov(PHOTO, DESKTOP, 90);
    expect(lookRoom(widest, DESKTOP, PHOTO).pitch).toBeCloseTo(0, 6);
    expect(lookRoom(60, DESKTOP, FULL).yaw).toBe(Number.POSITIVE_INFINITY);
  });
});

describe('sideOfView', () => {
  const view = { yaw: 0, pitch: 0 };

  it('sees a link in front of the camera', () => {
    expect(sideOfView(view, { yaw: 10, pitch: -8 }, 40, DESKTOP)).toBe('visible');
  });

  it('reports links beyond the edge of a narrow phone view by side', () => {
    expect(sideOfView(view, { yaw: 24, pitch: -8 }, 40, PHONE)).toBe('right');
    expect(sideOfView(view, { yaw: -24, pitch: -8 }, 40, PHONE)).toBe('left');
  });

  it('takes the shorter way round for links behind the camera', () => {
    expect(sideOfView({ yaw: 170, pitch: 0 }, { yaw: -100, pitch: 0 }, 60, DESKTOP)).toBe('right');
    expect(sideOfView({ yaw: -170, pitch: 0 }, { yaw: 100, pitch: 0 }, 60, DESKTOP)).toBe('left');
  });

  it('treats a link above or below the view as off screen', () => {
    expect(sideOfView(view, { yaw: 5, pitch: 40 }, 40, DESKTOP)).toBe('right');
  });
});
