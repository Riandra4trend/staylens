/**
 * Interface strings in English and Indonesian. The tour's language comes from
 * manifest.locale; before tour.json is read (the loading screen, a missing tour.json) the
 * browser's language decides.
 */

import type { Locale } from './manifest';

export interface Strings {
  readonly loading: string;
  readonly loadingScene: string;
  readonly tourMissing: string;
  readonly tourInvalid: string;
  readonly tourMissingHint: string;
  readonly retry: string;
  readonly sceneFailed: (scene: string) => string;
  readonly webglMissing: string;
  readonly preview: string;
  readonly previewNote: string;
  readonly stage: string;
  readonly controls: string;
  readonly zoomIn: string;
  readonly zoomOut: string;
  readonly scenes: string;
  readonly closeScenes: string;
  readonly sceneList: string;
  readonly sceneItem: (scene: string, position: number, total: number) => string;
  readonly sceneCount: (position: number, total: number) => string;
  readonly fullscreenEnter: string;
  readonly fullscreenExit: string;
  readonly motionOn: string;
  readonly motionOff: string;
  readonly motionDenied: string;
  readonly goTo: (scene: string) => string;
  readonly info: (title: string) => string;
  readonly nowShowing: (scene: string) => string;
  readonly contact: string;
  readonly whatsapp: string;
  readonly email: string;
  readonly website: string;
  readonly opensNewTab: string;
  readonly logoAlt: (title: string) => string;
  readonly generated: string;
  readonly plan: string;
  readonly planShow: string;
  readonly planHide: string;
  readonly planHere: (scene: string) => string;
}

const en: Strings = {
  loading: 'Loading the tour…',
  loadingScene: 'Loading…',
  tourMissing: 'This tour could not be loaded.',
  tourInvalid: 'This tour is not set up correctly.',
  tourMissingHint: 'Check your connection and try again.',
  retry: 'Try again',
  sceneFailed: (scene) => `The picture for “${scene}” could not be loaded.`,
  webglMissing: 'Your browser cannot display 3D graphics (WebGL), which this tour needs.',
  preview: 'Preview',
  previewNote: 'Preview of your virtual tour',
  stage: 'Tour view. Drag or use the arrow keys to look around, plus and minus to zoom.',
  controls: 'View controls',
  zoomIn: 'Zoom in',
  zoomOut: 'Zoom out',
  scenes: 'Rooms',
  closeScenes: 'Close the list of rooms',
  sceneList: 'Rooms in this tour',
  sceneItem: (scene, position, total) => `${scene}, room ${position} of ${total}`,
  sceneCount: (position, total) => `${position} / ${total}`,
  fullscreenEnter: 'Full screen',
  fullscreenExit: 'Leave full screen',
  motionOn: 'Look around by moving your phone',
  motionOff: 'Stop following the phone',
  motionDenied: 'Motion sensors are not available.',
  goTo: (scene) => `Go to ${scene}`,
  info: (title) => `About: ${title}`,
  nowShowing: (scene) => `Now showing ${scene}`,
  contact: 'Contact and booking',
  whatsapp: 'WhatsApp',
  email: 'Email',
  website: 'Website',
  opensNewTab: 'opens in a new tab',
  logoAlt: (title) => `${title} logo`,
  generated: 'Areas outside the original photo are AI-generated',
  plan: 'Floor plan',
  planShow: 'Show the floor plan',
  planHide: 'Hide the floor plan',
  planHere: (scene) => `${scene}, you are here`,
};

const id: Strings = {
  loading: 'Memuat tur…',
  loadingScene: 'Memuat…',
  tourMissing: 'Tur ini tidak dapat dimuat.',
  tourInvalid: 'Tur ini belum diatur dengan benar.',
  tourMissingHint: 'Periksa koneksi Anda lalu coba lagi.',
  retry: 'Coba lagi',
  sceneFailed: (scene) => `Gambar untuk “${scene}” tidak dapat dimuat.`,
  webglMissing: 'Peramban Anda tidak dapat menampilkan grafik 3D (WebGL) yang diperlukan tur ini.',
  preview: 'Pratinjau',
  previewNote: 'Pratinjau tur virtual Anda',
  stage:
    'Tampilan tur. Seret atau gunakan tombol panah untuk melihat sekeliling, plus dan minus untuk zoom.',
  controls: 'Kontrol tampilan',
  zoomIn: 'Perbesar',
  zoomOut: 'Perkecil',
  scenes: 'Ruangan',
  closeScenes: 'Tutup daftar ruangan',
  sceneList: 'Ruangan dalam tur ini',
  sceneItem: (scene, position, total) => `${scene}, ruangan ${position} dari ${total}`,
  sceneCount: (position, total) => `${position} / ${total}`,
  fullscreenEnter: 'Layar penuh',
  fullscreenExit: 'Keluar dari layar penuh',
  motionOn: 'Lihat sekeliling dengan menggerakkan ponsel',
  motionOff: 'Berhenti mengikuti gerakan ponsel',
  motionDenied: 'Sensor gerak tidak tersedia.',
  goTo: (scene) => `Ke ${scene}`,
  info: (title) => `Tentang: ${title}`,
  nowShowing: (scene) => `Menampilkan ${scene}`,
  contact: 'Kontak dan pemesanan',
  whatsapp: 'WhatsApp',
  email: 'Email',
  website: 'Situs web',
  opensNewTab: 'terbuka di tab baru',
  logoAlt: (title) => `Logo ${title}`,
  generated: 'Area di luar foto asli dibuat AI',
  plan: 'Denah',
  planShow: 'Tampilkan denah',
  planHide: 'Sembunyikan denah',
  planHere: (scene) => `${scene}, Anda di sini`,
};

const STRINGS: Record<Locale, Strings> = { en, id };

export function strings(locale: Locale): Strings {
  return STRINGS[locale];
}

/** Locale for the moments before tour.json is known. */
export function browserLocale(languages: readonly string[]): Locale {
  const first = languages[0]?.toLowerCase() ?? '';
  return first === 'id' || first.startsWith('id-') ? 'id' : 'en';
}
