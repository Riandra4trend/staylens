/**
 * Branding colours become CSS custom properties on the app root. The text colour laid over
 * each brand colour is chosen by WCAG contrast, so any colour an owner picks stays readable.
 */

import type { ManifestBranding } from './manifest';

const DARK_TEXT = '#0b1220';
const LIGHT_TEXT = '#ffffff';

function channel(value: number): number {
  const unit = value / 255;
  return unit <= 0.04045 ? unit / 12.92 : ((unit + 0.055) / 1.055) ** 2.4;
}

/** WCAG relative luminance (0 = black, 1 = white) of a `#RRGGBB` colour. */
export function luminance(hex: string): number {
  const red = Number.parseInt(hex.slice(1, 3), 16);
  const green = Number.parseInt(hex.slice(3, 5), 16);
  const blue = Number.parseInt(hex.slice(5, 7), 16);
  return 0.2126 * channel(red) + 0.7152 * channel(green) + 0.0722 * channel(blue);
}

export function contrastRatio(first: string, second: string): number {
  const a = luminance(first);
  const b = luminance(second);
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}

/** White or near-black, whichever contrasts more with `background`. */
export function readableTextColor(background: string): string {
  return contrastRatio(background, LIGHT_TEXT) >= contrastRatio(background, DARK_TEXT)
    ? LIGHT_TEXT
    : DARK_TEXT;
}

export function brandingVariables(branding: ManifestBranding): Record<string, string> {
  return {
    '--brand-primary': branding.primary_color,
    '--brand-on-primary': readableTextColor(branding.primary_color),
    '--brand-accent': branding.accent_color,
    '--brand-on-accent': readableTextColor(branding.accent_color),
    '--brand-bg': branding.background_color,
    '--brand-on-bg': readableTextColor(branding.background_color),
  };
}
