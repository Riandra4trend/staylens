/** Small DOM helpers. Text from tour.json only ever reaches the page through these. */

export function escapeHtml(value: string): string {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

type Attributes = Record<string, string | boolean>;

/**
 * Create an element. `children` are appended as nodes; a plain string becomes a text node,
 * so nothing passed here is ever parsed as HTML. Trusted markup (the icons) goes through
 * `html()` explicitly.
 */
export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attributes: Attributes = {},
  ...children: Array<Node | string>
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (value === false) {
      continue;
    }
    node.setAttribute(name, value === true ? '' : value);
  }
  node.append(...children);
  return node;
}

/** A span holding trusted markup, e.g. one of the inline SVG icons. */
export function html(markup: string, className = 'icon'): HTMLSpanElement {
  const span = el('span', { class: className });
  span.innerHTML = markup;
  return span;
}

export function prefersReducedMotion(): boolean {
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}
