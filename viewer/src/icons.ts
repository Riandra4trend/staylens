/** Inline SVG icons (24 x 24, stroke = currentColor). Drawn here; no icon font or sprite file. */

const open =
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24" ' +
  'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" ' +
  'stroke-linejoin="round" aria-hidden="true" focusable="false">';

function icon(body: string): string {
  return `${open}${body}</svg>`;
}

export const ICONS = {
  plus: icon('<path d="M12 5v14M5 12h14"/>'),
  minus: icon('<path d="M5 12h14"/>'),
  grid: icon(
    '<rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" ' +
      'height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/>' +
      '<rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/>',
  ),
  expand: icon('<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>'),
  compress: icon('<path d="M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5"/>'),
  phone: icon(
    '<rect x="7.5" y="3" width="9" height="18" rx="2"/><path d="M11 18h2M3 9c-.8 2-.8 4 0 6' +
      'M21 9c.8 2 .8 4 0 6"/>',
  ),
  arrowUp: icon('<path d="M6 14l6-6 6 6"/>'),
  chevronLeft: icon('<path d="M14.5 6l-6 6 6 6"/>'),
  chevronRight: icon('<path d="M9.5 6l6 6-6 6"/>'),
  info: icon('<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/>'),
  close: icon('<path d="M6 6l12 12M18 6L6 18"/>'),
  calendar: icon(
    '<rect x="3.5" y="5" width="17" height="15" rx="2"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
  ),
  chat: icon(
    '<path d="M20.5 11.5a8.5 8.5 0 0 1-12.6 7.4L3.5 20l1.2-4.2A8.5 8.5 0 1 1 20.5 11.5z"/>',
  ),
  mail: icon('<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3.5 7l8.5 6 8.5-6"/>'),
  globe: icon(
    '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.8 3 2.8 15 0 18M12 3c-2.8 3-2.8 15 0 18"/>',
  ),
  warning: icon('<path d="M12 4l9 16H3z"/><path d="M12 10v4.5M12 17.5v.3"/>'),
  map: icon(
    '<path d="M3 6.5L9 4l6 2.5L21 4v13.5L15 20l-6-2.5L3 20z"/><path d="M9 4v13.5M15 6.5V20"/>',
  ),
  sparkle: icon('<path d="M12 3l1.9 5.6L19.5 10.5l-5.6 1.9L12 18l-1.9-5.6L4.5 10.5l5.6-1.9z"/>'),
} as const;

export type IconName = keyof typeof ICONS;
