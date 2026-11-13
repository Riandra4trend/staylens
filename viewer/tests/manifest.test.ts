import { describe, expect, it } from 'vitest';

import { ManifestError, sceneFromHash, validateManifest } from '../src/manifest';

type Json = Record<string, unknown>;

function flatScene(overrides: Json = {}): Json {
  return {
    id: 'living-room',
    title: 'Living room',
    kind: 'flat',
    image: 'scenes/living-room-0a1b2c3d4e.jpg',
    thumb: 'scenes/living-room-thumb-0a1b2c3d4e.jpg',
    pano: {
      full_width: 7540,
      full_height: 3770,
      cropped_width: 1878,
      cropped_height: 1054,
      cropped_x: 2831,
      cropped_y: 1358,
    },
    yaw_range: [-44.832, 44.832],
    pitch_range: [-25.161, 25.161],
    links: [{ to: 'pool', yaw: 24, pitch: -8, label: 'Pool' }],
    hotspots: [{ yaw: -10, pitch: 4, title: 'Sofa', text: 'Hand made in Ubud.' }],
    initial_yaw: 0,
    initial_pitch: 0,
    ...overrides,
  };
}

function panoScene(overrides: Json = {}): Json {
  return {
    id: 'pool',
    title: 'Pool',
    kind: 'equirect',
    image: 'scenes/pool-1122334455.jpg',
    thumb: 'scenes/pool-thumb-1122334455.jpg',
    pano: {
      full_width: 4096,
      full_height: 2048,
      cropped_width: 4096,
      cropped_height: 2048,
      cropped_x: 0,
      cropped_y: 0,
    },
    yaw_range: null,
    pitch_range: null,
    links: [{ to: 'living-room', yaw: 180, pitch: -12, label: null }],
    hotspots: [],
    initial_yaw: 30,
    initial_pitch: 0,
    ...overrides,
  };
}

function manifest(overrides: Json = {}): Json {
  return {
    schema_version: 1,
    id: '5b0e7c1e-3f0a-4c55-9d4e-0f6a2f8f7a11',
    slug: 'villa-senja',
    title: 'Villa Senja',
    subtitle: 'Canggu, Bali',
    description: 'Three bedrooms and a pool.',
    locale: 'id',
    preview: false,
    start_scene: 'living-room',
    scenes: [flatScene(), panoScene()],
    branding: {
      primary_color: '#0F766E',
      accent_color: '#F59E0B',
      background_color: '#0B1220',
      logo: 'scenes/logo-99aabbccdd.png',
    },
    contact: {
      cta_label: 'Book this stay',
      booking_url: 'https://example.com/book',
      whatsapp: '6281234567890',
      email: 'stay@example.com',
      website: null,
    },
    autorotate: true,
    generated_at: '2026-11-14T02:00:00Z',
    ...overrides,
  };
}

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
  });

  it('fills the defaults of fields the builder may leave out', () => {
    const minimal = manifest();
    for (const key of ['subtitle', 'description', 'locale', 'preview', 'autorotate']) {
      delete minimal[key];
    }
    const scene = flatScene({ links: [{ to: 'pool', yaw: 10 }] });
    for (const key of ['hotspots', 'initial_yaw', 'initial_pitch', 'yaw_range', 'pitch_range']) {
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
