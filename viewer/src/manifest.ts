/**
 * The tour.json contract (staylens.schemas.tour.TourManifest) and its validation.
 *
 * tour.json is validated completely before anything is drawn: a hand-edited or truncated file
 * must produce one clear error screen, not a half-working tour. Fields the Python model fills
 * with defaults may be absent; everything else is required. URLs of images must be relative,
 * so a manifest can never make the viewer fetch from another origin, and link targets must be
 * http(s), so a manifest can never smuggle a `javascript:` URL into the call-to-action.
 */

export type SceneKind = 'flat' | 'equirect';
export type Locale = 'en' | 'id';

export interface PanoData {
  readonly full_width: number;
  readonly full_height: number;
  readonly cropped_width: number;
  readonly cropped_height: number;
  readonly cropped_x: number;
  readonly cropped_y: number;
}

export interface TourLink {
  readonly to: string;
  readonly yaw: number;
  readonly pitch: number;
  readonly label: string | null;
}

export interface TourHotspot {
  readonly yaw: number;
  readonly pitch: number;
  readonly title: string;
  readonly text: string | null;
}

export interface ManifestScene {
  readonly id: string;
  readonly title: string;
  readonly kind: SceneKind;
  readonly image: string;
  readonly thumb: string;
  readonly pano: PanoData;
  readonly yaw_range: readonly [number, number] | null;
  readonly pitch_range: readonly [number, number] | null;
  readonly links: readonly TourLink[];
  readonly hotspots: readonly TourHotspot[];
  readonly initial_yaw: number;
  readonly initial_pitch: number;
  /** Only the photo area is real; the rest of the sphere was generated. */
  readonly generated: boolean;
  /** Where the camera stood on the floor plan, as fractions of its width and height. */
  readonly plan_position: readonly [number, number] | null;
}

export interface ManifestPlan {
  readonly image: string;
  readonly width: number;
  readonly height: number;
}

export interface ManifestBranding {
  readonly primary_color: string;
  readonly accent_color: string;
  readonly background_color: string;
  readonly logo: string | null;
}

export interface TourContact {
  readonly cta_label: string;
  readonly booking_url: string | null;
  readonly whatsapp: string | null;
  readonly email: string | null;
  readonly website: string | null;
}

export interface TourManifest {
  readonly schema_version: 1;
  readonly id: string;
  readonly slug: string;
  readonly title: string;
  readonly subtitle: string | null;
  readonly description: string | null;
  readonly locale: Locale;
  readonly preview: boolean;
  readonly start_scene: string;
  readonly scenes: readonly ManifestScene[];
  readonly branding: ManifestBranding;
  readonly contact: TourContact;
  readonly autorotate: boolean;
  readonly plan: ManifestPlan | null;
}

/** tour.json does not match the contract; `message` names the offending field. */
export class ManifestError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'ManifestError';
  }
}

type Json = Record<string, unknown>;

const COLOR = /^#[0-9a-fA-F]{6}$/;
const HAS_SCHEME = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;
const HTTP_URL = /^https?:\/\/[^\s]+$/i;
const EMAIL = /^[^\s@]+@[^\s@]+$/;
const WHATSAPP = /^\d{8,15}$/;

function fail(path: string, problem: string): never {
  throw new ManifestError(`${path}: ${problem}`);
}

function object(value: unknown, path: string): Json {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    fail(path, 'must be an object');
  }
  return value as Json;
}

function text(value: unknown, path: string): string {
  if (typeof value !== 'string' || value === '') {
    fail(path, 'must be a non-empty string');
  }
  return value;
}

function optionalText(value: unknown, path: string): string | null {
  if (value === undefined || value === null) {
    return null;
  }
  if (typeof value !== 'string') {
    fail(path, 'must be a string or null');
  }
  return value.trim() === '' ? null : value;
}

function number(value: unknown, path: string, min: number, max: number): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    fail(path, 'must be a number');
  }
  if (value < min || value > max) {
    fail(path, `must be between ${min} and ${max}`);
  }
  return value;
}

function integer(value: unknown, path: string, min: number): number {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < min) {
    fail(path, `must be an integer of at least ${min}`);
  }
  return value;
}

function flag(value: unknown, path: string, fallback: boolean): boolean {
  if (value === undefined) {
    return fallback;
  }
  if (typeof value !== 'boolean') {
    fail(path, 'must be true or false');
  }
  return value;
}

function list(value: unknown, path: string): unknown[] {
  if (value === undefined) {
    return [];
  }
  if (!Array.isArray(value)) {
    fail(path, 'must be a list');
  }
  return value;
}

function relativeUrl(value: unknown, path: string): string {
  const url = text(value, path);
  if (HAS_SCHEME.test(url) || url.startsWith('//') || url.startsWith('\\')) {
    fail(path, 'must be a URL relative to tour.json');
  }
  return url;
}

function httpUrl(value: unknown, path: string): string | null {
  const url = optionalText(value, path);
  if (url !== null && !HTTP_URL.test(url)) {
    fail(path, 'must be an http(s) URL');
  }
  return url;
}

function range(value: unknown, path: string, min: number, max: number): [number, number] | null {
  if (value === undefined || value === null) {
    return null;
  }
  if (!Array.isArray(value) || value.length !== 2) {
    fail(path, 'must be [min, max] or null');
  }
  const low = number(value[0], `${path}[0]`, min, max);
  const high = number(value[1], `${path}[1]`, min, max);
  if (low >= high) {
    fail(path, 'must be ordered: min below max');
  }
  return [low, high];
}

function planPosition(value: unknown, path: string): [number, number] | null {
  if (value === undefined || value === null) {
    return null;
  }
  if (!Array.isArray(value) || value.length !== 2) {
    fail(path, 'must be [x, y] or null');
  }
  return [number(value[0], `${path}[0]`, 0, 1), number(value[1], `${path}[1]`, 0, 1)];
}

function plan(value: unknown, path: string): ManifestPlan | null {
  if (value === undefined || value === null) {
    return null;
  }
  const raw = object(value, path);
  return {
    image: relativeUrl(raw['image'], `${path}.image`),
    width: integer(raw['width'], `${path}.width`, 1),
    height: integer(raw['height'], `${path}.height`, 1),
  };
}

function panoData(value: unknown, path: string): PanoData {
  const raw = object(value, path);
  const pano: PanoData = {
    full_width: integer(raw['full_width'], `${path}.full_width`, 1),
    full_height: integer(raw['full_height'], `${path}.full_height`, 1),
    cropped_width: integer(raw['cropped_width'], `${path}.cropped_width`, 1),
    cropped_height: integer(raw['cropped_height'], `${path}.cropped_height`, 1),
    cropped_x: integer(raw['cropped_x'], `${path}.cropped_x`, 0),
    cropped_y: integer(raw['cropped_y'], `${path}.cropped_y`, 0),
  };
  if (
    pano.cropped_x + pano.cropped_width > pano.full_width ||
    pano.cropped_y + pano.cropped_height > pano.full_height
  ) {
    fail(path, 'the cropped area must lie inside the full sphere');
  }
  return pano;
}

function scene(value: unknown, path: string): ManifestScene {
  const raw = object(value, path);
  const kind = raw['kind'];
  if (kind !== 'flat' && kind !== 'equirect') {
    fail(`${path}.kind`, 'must be "flat" or "equirect"');
  }
  const links = list(raw['links'], `${path}.links`).map((item, index): TourLink => {
    const at = `${path}.links[${index}]`;
    const link = object(item, at);
    return {
      to: text(link['to'], `${at}.to`),
      yaw: number(link['yaw'], `${at}.yaw`, -180, 180),
      pitch: number(link['pitch'] ?? -12, `${at}.pitch`, -90, 90),
      label: optionalText(link['label'], `${at}.label`),
    };
  });
  const hotspots = list(raw['hotspots'], `${path}.hotspots`).map((item, index): TourHotspot => {
    const at = `${path}.hotspots[${index}]`;
    const hotspot = object(item, at);
    return {
      yaw: number(hotspot['yaw'], `${at}.yaw`, -180, 180),
      pitch: number(hotspot['pitch'] ?? 0, `${at}.pitch`, -90, 90),
      title: text(hotspot['title'], `${at}.title`),
      text: optionalText(hotspot['text'], `${at}.text`),
    };
  });
  return {
    id: text(raw['id'], `${path}.id`),
    title: text(raw['title'], `${path}.title`),
    kind,
    image: relativeUrl(raw['image'], `${path}.image`),
    thumb: relativeUrl(raw['thumb'], `${path}.thumb`),
    pano: panoData(raw['pano'], `${path}.pano`),
    yaw_range: range(raw['yaw_range'], `${path}.yaw_range`, -180, 180),
    pitch_range: range(raw['pitch_range'], `${path}.pitch_range`, -90, 90),
    links,
    hotspots,
    initial_yaw: number(raw['initial_yaw'] ?? 0, `${path}.initial_yaw`, -180, 180),
    initial_pitch: number(raw['initial_pitch'] ?? 0, `${path}.initial_pitch`, -90, 90),
    generated: flag(raw['generated'], `${path}.generated`, false),
    plan_position: planPosition(raw['plan_position'], `${path}.plan_position`),
  };
}

function color(value: unknown, path: string): string {
  const hex = text(value, path);
  if (!COLOR.test(hex)) {
    fail(path, 'must be a colour like #0F766E');
  }
  return hex;
}

function contact(value: unknown, path: string): TourContact {
  const raw = object(value, path);
  const whatsapp = optionalText(raw['whatsapp'], `${path}.whatsapp`);
  if (whatsapp !== null && !WHATSAPP.test(whatsapp)) {
    fail(`${path}.whatsapp`, 'must be 8 to 15 digits with the country code');
  }
  const email = optionalText(raw['email'], `${path}.email`);
  if (email !== null && !EMAIL.test(email)) {
    fail(`${path}.email`, 'must be an email address');
  }
  return {
    cta_label: optionalText(raw['cta_label'], `${path}.cta_label`) ?? 'Book this stay',
    booking_url: httpUrl(raw['booking_url'], `${path}.booking_url`),
    whatsapp,
    email,
    website: httpUrl(raw['website'], `${path}.website`),
  };
}

/** Parse the content of tour.json; throws ManifestError naming the first problem. */
export function validateManifest(data: unknown): TourManifest {
  const raw = object(data, 'tour.json');
  if (raw['schema_version'] !== 1) {
    fail('schema_version', 'this viewer reads schema version 1');
  }
  const locale = raw['locale'] ?? 'en';
  if (locale !== 'en' && locale !== 'id') {
    fail('locale', 'must be "en" or "id"');
  }
  const rawScenes = list(raw['scenes'], 'scenes');
  if (rawScenes.length === 0) {
    fail('scenes', 'a tour needs at least one scene');
  }
  const scenes = rawScenes.map((item, index) => scene(item, `scenes[${index}]`));
  const ids = new Set<string>();
  for (const item of scenes) {
    if (ids.has(item.id)) {
      fail('scenes', `scene id "${item.id}" is used twice`);
    }
    ids.add(item.id);
  }
  for (const item of scenes) {
    for (const link of item.links) {
      if (!ids.has(link.to)) {
        fail(`scene "${item.id}"`, `links to unknown scene "${link.to}"`);
      }
      if (link.to === item.id) {
        fail(`scene "${item.id}"`, 'links to itself');
      }
    }
  }
  const startScene = text(raw['start_scene'], 'start_scene');
  if (!ids.has(startScene)) {
    fail('start_scene', `"${startScene}" is not a scene id`);
  }
  const branding = object(raw['branding'], 'branding');
  const logo = optionalText(branding['logo'], 'branding.logo');
  return {
    schema_version: 1,
    id: text(raw['id'], 'id'),
    slug: text(raw['slug'], 'slug'),
    title: text(raw['title'], 'title'),
    subtitle: optionalText(raw['subtitle'], 'subtitle'),
    description: optionalText(raw['description'], 'description'),
    locale,
    preview: flag(raw['preview'], 'preview', false),
    start_scene: startScene,
    scenes,
    branding: {
      primary_color: color(branding['primary_color'], 'branding.primary_color'),
      accent_color: color(branding['accent_color'], 'branding.accent_color'),
      background_color: color(branding['background_color'], 'branding.background_color'),
      logo: logo === null ? null : relativeUrl(logo, 'branding.logo'),
    },
    contact: contact(raw['contact'], 'contact'),
    autorotate: flag(raw['autorotate'], 'autorotate', true),
    plan: plan(raw['plan'], 'plan'),
  };
}

/** Scene named by a `#scene-id` deep link, or the tour's start scene. */
export function sceneFromHash(manifest: TourManifest, hash: string): ManifestScene {
  let wanted = hash.replace(/^#/, '');
  try {
    wanted = decodeURIComponent(wanted);
  } catch {
    // A malformed escape cannot name a scene; fall through to the start scene.
  }
  const found =
    manifest.scenes.find((item) => item.id === wanted) ??
    manifest.scenes.find((item) => item.id === manifest.start_scene);
  if (found === undefined) {
    throw new ManifestError('start_scene: is not a scene id');
  }
  return found;
}
