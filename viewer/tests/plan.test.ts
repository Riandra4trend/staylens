import { describe, expect, it } from 'vitest';

import { strings } from '../src/i18n';
import { validateManifest } from '../src/manifest';
import { markerStates, planMarkers } from '../src/plan';
import { flatScene, manifest, panoScene } from './fixtures';

const tour = validateManifest(
  manifest({
    scenes: [
      flatScene({ plan_position: [0.25, 0.5] }),
      panoScene({ plan_position: [1, 0] }),
      panoScene({ id: 'garden', title: 'Garden', links: [], plan_position: null }),
    ],
  }),
);

describe('planMarkers', () => {
  it('places every scene with a plan position at x * width, y * height of the plan', () => {
    expect(planMarkers(tour)).toEqual([
      { sceneId: 'living-room', title: 'Living room', x: 300, y: 400, left: 25, top: 50 },
      { sceneId: 'pool', title: 'Pool', x: 1200, y: 0, left: 100, top: 0 },
    ]);
  });

  it('has no markers without a plan', () => {
    expect(planMarkers(validateManifest(manifest({ plan: null })))).toEqual([]);
  });
});

describe('markerStates', () => {
  const markers = planMarkers(tour);

  it('highlights the current scene and names it as where the visitor is', () => {
    const text = strings('en');
    expect(markerStates(markers, 'pool', text)).toEqual([
      { sceneId: 'living-room', current: false, label: 'Go to Living room' },
      { sceneId: 'pool', current: true, label: 'Pool, you are here' },
    ]);
  });

  it('highlights nothing while the current scene is not on the plan', () => {
    const states = markerStates(markers, 'garden', strings('id'));
    expect(states.map((state) => state.current)).toEqual([false, false]);
    expect(states.map((state) => state.label)).toEqual(['Ke Living room', 'Ke Pool']);
    expect(markerStates(markers, null, strings('en')).some((state) => state.current)).toBe(false);
  });
});
