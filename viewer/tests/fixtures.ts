/** tour.json content as the Python builder writes it, for the tests. */

export type Json = Record<string, unknown>;

export function flatScene(overrides: Json = {}): Json {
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
    generated: false,
    plan_position: [0.25, 0.5],
    ...overrides,
  };
}

export function panoScene(overrides: Json = {}): Json {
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
    generated: true,
    plan_position: null,
    ...overrides,
  };
}

export function manifest(overrides: Json = {}): Json {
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
    plan: { image: 'scenes/plan-5566778899.png', width: 1200, height: 800 },
    generated_at: '2026-11-14T02:00:00Z',
    ...overrides,
  };
}
