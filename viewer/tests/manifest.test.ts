import { describe, expect, it } from 'vitest';

import { ManifestError, sceneFromHash, validateManifest } from '../src/manifest';
import { flatScene, manifest, panoScene, type Json } from './fixtures';

function problem(data: unknown): string {
  try {
    validateManifest(data);
  } catch (error) {
    if (error instanceof ManifestError) {
      return error.message;
    }
    throw error;
  }
  throw new Error('the manifest was accepted');
}

describe('validateManifest', () => {
  it('reads a complete manifest', () => {
    const tour = validateManifest(manifest());
    expect(tour.title).toBe('Villa Senja');
    expect(tour.locale).toBe('id');
    expect(tour.scenes.map((scene) => scene.id)).toEqual(['living-room', 'pool']);
    const [flat, pano] = tour.scenes;
    expect(flat?.yaw_range).toEqual([-44.832, 44.832]);
    expect(flat?.links).toEqual([{ to: 'pool', yaw: 24, pitch: -8, label: 'Pool' }]);
    expect(flat?.hotspots[0]?.text).toBe('Hand made in Ubud.');
    expect(pano?.yaw_range).toBeNull();
    expect(pano?.pano.full_width).toBe(4096);
    expect(tour.contact.whatsapp).toBe('6281234567890');
    expect(tour.contact.website).toBeNull();
    expect(tour.branding.logo).toBe('scenes/logo-99aabbccdd.png');
    expect(flat?.generated).toBe(false);
    expect(flat?.plan_position).toEqual([0.25, 0.5]);
    expect(pano?.generated).toBe(true);
    expect(pano?.plan_position).toBeNull();
    expect(tour.plan).toEqual({ image: 'scenes/plan-5566778899.png', width: 1200, height: 800 });
  });

  it('fills the defaults of fields the builder may leave out', () => {
    const minimal = manifest();
    for (const key of ['subtitle', 'description', 'locale', 'preview', 'autorotate', 'plan']) {
      delete minimal[key];
    }
    const scene = flatScene({ links: [{ to: 'pool', yaw: 10 }] });
    for (const key of [
      'hotspots',
      'initial_yaw',
      'initial_pitch',
      'yaw_range',
      'pitch_range',
      'generated',
      'plan_position',
    ]) {
      delete scene[key];
    }
    minimal['scenes'] = [scene, panoScene()];
    minimal['branding'] = {
      primary_color: '#000000',
      accent_color: '#ffffff',
      background_color: '#123456',
    };
    minimal['contact'] = {};
    const tour = validateManifest(minimal);
    expect(tour.locale).toBe('en');
    expect(tour.preview).toBe(false);
    expect(tour.autorotate).toBe(true);
    expect(tour.plan).toBeNull();
    expect(tour.subtitle).toBeNull();
    expect(tour.branding.logo).toBeNull();
    expect(tour.contact).toEqual({
      cta_label: 'Book this stay',
      booking_url: null,
      whatsapp: null,
      email: null,
      website: null,
    });
    expect(tour.scenes[0]?.links[0]).toEqual({ to: 'pool', yaw: 10, pitch: -12, label: null });
    expect(tour.scenes[0]?.hotspots).toEqual([]);
    expect(tour.scenes[0]?.yaw_range).toBeNull();
    expect(tour.scenes[0]?.initial_yaw).toBe(0);
    expect(tour.scenes[0]?.generated).toBe(false);
    expect(tour.scenes[0]?.plan_position).toBeNull();
    expect(validateManifest(manifest({ plan: null })).plan).toBeNull();
  });

  it('rejects plan positions off the plan and a malformed plan', () => {
    const withPosition = (plan_position: unknown): Json =>
      manifest({ scenes: [flatScene({ plan_position }), panoScene()] });
    expect(problem(withPosition([1.2, 0.5]))).toContain('scenes[0].plan_position[0]');
    expect(problem(withPosition([0.5, -0.1]))).toContain('scenes[0].plan_position[1]');
    expect(problem(withPosition([0.5]))).toContain('[x, y]');
    expect(problem(withPosition('middle'))).toContain('[x, y]');
    expect(
      problem(manifest({ scenes: [flatScene(), panoScene({ generated: 'yes' })] })),
    ).toContain('scenes[1].generated');
    const plan = manifest()['plan'] as Json;
    expect(problem(manifest({ plan: { ...plan, image: 'https://cdn.example/plan.png' } }))).toContain(
      'plan.image: must be a URL relative to tour.json',
    );
    expect(problem(manifest({ plan: { ...plan, width: 0 } }))).toContain('plan.width');
    expect(problem(manifest({ plan: { ...plan, height: 1.5 } }))).toContain('plan.height');
    expect(problem(manifest({ plan: 'scenes/plan.png' }))).toContain('plan: must be an object');
  });

  it('rejects anything that is not a version 1 manifest object', () => {
    expect(problem(null)).toContain('must be an object');
    expect(problem([])).toContain('must be an object');
    expect(problem(manifest({ schema_version: 2 }))).toContain('schema_version');
  });

  it('names the missing or malformed field', () => {
    expect(problem(manifest({ title: '' }))).toBe('title: must be a non-empty string');
    expect(problem(manifest({ scenes: [] }))).toContain('at least one scene');
    expect(problem(manifest({ locale: 'fr' }))).toContain('locale');
    expect(problem(manifest({ preview: 'yes' }))).toContain('preview');
    expect(problem(manifest({ scenes: [flatScene({ kind: 'cube' }), panoScene()] }))).toContain(
      'scenes[0].kind',
    );
    expect(problem(manifest({ scenes: [flatScene({ pano: undefined }), panoScene()] }))).toContain(
      'scenes[0].pano',
    );
  });

  it('rejects a scene graph that does not close', () => {
    expect(problem(manifest({ start_scene: 'garden' }))).toContain('start_scene');
    expect(problem(manifest({ scenes: [flatScene(), flatScene()] }))).toContain('used twice');
    expect(
      problem(manifest({ scenes: [flatScene({ links: [{ to: 'garden', yaw: 0 }] }), panoScene()] })),
    ).toContain('unknown scene "garden"');
    expect(
      problem(
        manifest({ scenes: [flatScene({ links: [{ to: 'living-room', yaw: 0 }] }), panoScene()] }),
      ),
    ).toContain('links to itself');
  });

  it('rejects angles and ranges outside the sphere', () => {
    const withScene = (overrides: Json): Json =>
      manifest({ scenes: [flatScene(overrides), panoScene()] });
    expect(problem(withScene({ yaw_range: [30, -30] }))).toContain('ordered');
    expect(problem(withScene({ yaw_range: [-200, 10] }))).toContain('yaw_range[0]');
    expect(problem(withScene({ pitch_range: [-10, 95] }))).toContain('pitch_range[1]');
    expect(problem(withScene({ yaw_range: [0] }))).toContain('[min, max]');
    expect(problem(withScene({ initial_pitch: 120 }))).toContain('initial_pitch');
    expect(problem(withScene({ links: [{ to: 'pool', yaw: 'left' }] }))).toContain('links[0].yaw');
    expect(problem(withScene({ hotspots: [{ yaw: 0, pitch: 0 }] }))).toContain('hotspots[0].title');
  });

  it('rejects pano data whose cropped area sticks out of the sphere', () => {
    const pano = { ...(flatScene()['pano'] as Json), cropped_x: 6000 };
    expect(problem(manifest({ scenes: [flatScene({ pano }), panoScene()] }))).toContain(
      'inside the full sphere',
    );
    const broken = { ...(flatScene()['pano'] as Json), full_width: 0 };
    expect(problem(manifest({ scenes: [flatScene({ pano: broken }), panoScene()] }))).toContain(
      'pano.full_width',
    );
  });

  it('accepts only relative image URLs, so no other origin is ever contacted', () => {
    for (const image of [
      'https://cdn.example.com/a.jpg',
      '//cdn.example.com/a.jpg',
      'data:image/png;base64,AAAA',
      'javascript:alert(1)',
    ]) {
      expect(problem(manifest({ scenes: [flatScene({ image }), panoScene()] }))).toContain(
        'scenes[0].image: must be a URL relative to tour.json',
      );
    }
    const branding = { ...(manifest()['branding'] as Json), logo: 'https://example.com/logo.png' };
    expect(problem(manifest({ branding }))).toContain('branding.logo');
  });

  it('accepts only http(s) links and plausible contact details', () => {
    const withContact = (overrides: Json): Json =>
      manifest({ contact: { ...(manifest()['contact'] as Json), ...overrides } });
    expect(problem(withContact({ booking_url: 'javascript:alert(1)' }))).toContain(
      'contact.booking_url: must be an http(s) URL',
    );
    expect(problem(withContact({ website: 'example.com' }))).toContain('contact.website');
    expect(problem(withContact({ whatsapp: '+62 812' }))).toContain('contact.whatsapp');
    expect(problem(withContact({ email: 'not an address' }))).toContain('contact.email');
  });

  it('rejects colours that are not #RRGGBB', () => {
    const branding = { ...(manifest()['branding'] as Json), accent_color: 'red' };
    expect(problem(manifest({ branding }))).toContain('branding.accent_color');
  });
});

describe('sceneFromHash', () => {
  const tour = validateManifest(manifest());

  it('opens the scene named by a deep link', () => {
    expect(sceneFromHash(tour, '#pool').id).toBe('pool');
    expect(sceneFromHash(tour, 'pool').id).toBe('pool');
  });

  it('falls back to the start scene for an empty, unknown or malformed hash', () => {
    expect(sceneFromHash(tour, '').id).toBe('living-room');
    expect(sceneFromHash(tour, '#garden').id).toBe('living-room');
    expect(sceneFromHash(tour, '#%E0%A4%A').id).toBe('living-room');
  });
});
