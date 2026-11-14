/**
 * Page shell of the tour: loads ./tour.json, validates it and builds the interface around the
 * panorama stage (header with branding, call-to-action, scene controls, loading and error
 * states). Everything is created from the manifest at runtime, so one built viewer serves
 * every tour; the Python site builder only fills the <head> marker of index.html.
 *
 * Every URL is relative to the page: the same files work at the root of a sub-domain and under
 * a path prefix. No request leaves the tour's own origin.
 */

import '@photo-sphere-viewer/core/index.css';
import '@photo-sphere-viewer/markers-plugin/index.css';
import '@photo-sphere-viewer/virtual-tour-plugin/index.css';
import '@photo-sphere-viewer/gallery-plugin/index.css';
import './styles.css';

import { brandingVariables } from './branding';
import { contactActions, type ContactKind } from './contact';
import { el, html } from './dom';
import { ICONS, type IconName } from './icons';
import { browserLocale, strings, type Strings } from './i18n';
import {
  ManifestError,
  sceneFromHash,
  validateManifest,
  type ManifestScene,
  type TourManifest,
} from './manifest';
import { PlanMap } from './plan';
import { Stage, WebGLMissingError, type EdgeLink } from './stage';

const NOTICE_MS = 4000;
const CONTACT_ICONS: Record<ContactKind, IconName> = {
  booking: 'calendar',
  whatsapp: 'chat',
  email: 'mail',
  website: 'globe',
};

function requireElement<T extends HTMLElement>(id: string): T {
  const found = document.getElementById(id);
  if (found === null) {
    throw new Error(`index.html is missing #${id}`);
  }
  return found as T;
}

const app = requireElement<HTMLDivElement>('app');

function showFatal(title: string, detail: string, text: Strings, retry: boolean): void {
  const panel = el(
    'div',
    { class: 'fatal', role: 'alert' },
    html(ICONS.warning, 'fatal__icon'),
    el('h1', { class: 'fatal__title' }, title),
    el('p', { class: 'fatal__detail' }, detail),
  );
  if (retry) {
    const button = el('button', { type: 'button', class: 'button' }, text.retry);
    button.addEventListener('click', () => window.location.reload());
    panel.append(button);
  }
  app.replaceChildren(panel);
}

function iconButton(icon: IconName, label: string, className = ''): HTMLButtonElement {
  return el(
    'button',
    { type: 'button', class: `tool ${className}`.trim(), 'aria-label': label, title: label },
    html(ICONS[icon]),
  );
}

function buildHeader(manifest: TourManifest, text: Strings): HTMLElement {
  const brand = el('div', { class: 'brand' });
  if (manifest.branding.logo !== null) {
    brand.append(
      el('img', {
        class: 'brand__logo',
        src: manifest.branding.logo,
        alt: text.logoAlt(manifest.title),
        decoding: 'async',
      }),
    );
  }
  const words = el(
    'div',
    { class: 'brand__text' },
    el('h1', { class: 'brand__title' }, manifest.title),
  );
  if (manifest.subtitle !== null) {
    words.append(el('p', { class: 'brand__subtitle' }, manifest.subtitle));
  }
  brand.append(words);
  return el('header', { class: 'topbar' }, brand);
}

/** The call-to-action, or null when the tour is a preview or names no way to get in touch. */
function buildContact(manifest: TourManifest, text: Strings): HTMLElement | null {
  const actions = manifest.preview ? [] : contactActions(manifest.contact);
  if (actions.length === 0) {
    return null;
  }
  const labels: Record<ContactKind, string> = {
    booking: manifest.contact.cta_label,
    whatsapp: text.whatsapp,
    email: text.email,
    website: text.website,
  };
  const nav = el('nav', { class: 'cta', 'aria-label': text.contact });
  actions.forEach((action, index) => {
    const primary = index === 0;
    const label = primary ? manifest.contact.cta_label : labels[action.kind];
    const name = primary && action.kind !== 'booking' ? `${label} (${labels[action.kind]})` : label;
    const link = el(
      'a',
      {
        class: primary ? 'cta__link cta__link--primary' : 'cta__link',
        href: action.href,
        'aria-label': action.external ? `${name} (${text.opensNewTab})` : name,
        title: name,
      },
      html(ICONS[CONTACT_ICONS[action.kind]]),
      el('span', { class: 'cta__label' }, label),
    );
    if (action.external) {
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
    }
    nav.append(link);
  });
  return nav;
}

function startTour(manifest: TourManifest): void {
  const text = strings(manifest.locale);
  document.documentElement.lang = manifest.locale;
  if (document.title === '') {
    document.title = manifest.title;
  }
  for (const [name, value] of Object.entries(brandingVariables(manifest.branding))) {
    app.style.setProperty(name, value);
  }

  const view = el('div', {
    class: 'stage__view',
    tabindex: '0',
    role: 'application',
    'aria-label': text.stage,
  });
  const edgeLeft = el('div', { class: 'edge edge--left' });
  const edgeRight = el('div', { class: 'edge edge--right' });
  const sceneTitle = el('p', { class: 'hud__title' });
  const sceneCount = el('span', { class: 'hud__count' });
  const scenesButton = el(
    'button',
    { type: 'button', class: 'tool tool--scenes', 'aria-expanded': 'false' },
    html(ICONS.grid),
    el('span', { class: 'tool__label' }, text.scenes),
    sceneCount,
  );
  const zoomOut = iconButton('minus', text.zoomOut);
  const zoomIn = iconButton('plus', text.zoomIn);
  const motion = iconButton('phone', text.motionOn, 'tool--motion');
  motion.hidden = true;
  motion.setAttribute('aria-pressed', 'false');
  const fullscreen = iconButton('expand', text.fullscreenEnter);
  fullscreen.hidden = !document.fullscreenEnabled;
  const tools = el(
    'div',
    { class: 'hud__tools', role: 'group', 'aria-label': text.controls },
    zoomOut,
    zoomIn,
    motion,
    fullscreen,
  );
  const sceneBox = el('div', { class: 'hud__scene' }, sceneTitle);
  if (manifest.scenes.length > 1) {
    sceneBox.prepend(scenesButton);
  }
  const hud = el('div', { class: 'hud' }, sceneBox, tools);
  const notice = el('div', { class: 'notice', role: 'status', 'aria-live': 'polite' });
  notice.hidden = true;
  const errorText = el('p', { class: 'scene-error__text' });
  const errorRetry = el('button', { type: 'button', class: 'button' }, text.retry);
  const sceneError = el(
    'div',
    { class: 'scene-error', role: 'alert' },
    html(ICONS.warning, 'scene-error__icon'),
    errorText,
    errorRetry,
  );
  sceneError.hidden = true;
  const announcer = el('div', { class: 'sr-only', 'aria-live': 'polite' });
  // Shown while the current scene's sphere was generated around the photo; plain text that
  // is always readable, but small and out of the way of the controls.
  const generatedNote = el(
    'p',
    { class: 'ai-note', role: 'note' },
    html(ICONS.sparkle, 'ai-note__icon'),
    el('span', {}, text.generated),
  );
  generatedNote.hidden = true;
  const stageBox = el(
    'main',
    { class: manifest.preview ? 'stage stage--preview' : 'stage' },
    view,
    edgeLeft,
    edgeRight,
    generatedNote,
    hud,
    notice,
    sceneError,
  );
  if (manifest.preview) {
    stageBox.append(
      el('div', { class: 'ribbon', role: 'note', 'aria-label': text.previewNote }, text.preview),
    );
  }
  const plan =
    manifest.plan === null ? null : new PlanMap(manifest, text, (id) => void stage.goTo(id));
  if (plan !== null) {
    stageBox.append(plan.element);
  }

  const parts: HTMLElement[] = [buildHeader(manifest, text)];
  const contact = buildContact(manifest, text);
  if (contact !== null) {
    parts.push(contact);
  }
  parts.push(stageBox, announcer);
  app.replaceChildren(...parts);

  let noticeTimer = 0;
  let failedScene: ManifestScene | null = null;

  const edgeChip = (link: EdgeLink): HTMLButtonElement => {
    const chip = el(
      'button',
      { type: 'button', class: 'edge__chip', 'aria-label': text.goTo(link.label) },
      html(link.side === 'left' ? ICONS.chevronLeft : ICONS.chevronRight),
      el('span', { class: 'edge__label', 'aria-hidden': 'true' }, link.label),
    );
    chip.addEventListener('click', () => void stage.goTo(link.sceneId));
    return chip;
  };

  const stage = new Stage(view, manifest, text, {
    sceneLoading: () => {
      sceneError.hidden = true;
      generatedNote.hidden = true;
      failedScene = null;
    },
    sceneShown: (scene) => {
      const position = manifest.scenes.indexOf(scene) + 1;
      sceneTitle.textContent = scene.title;
      sceneCount.textContent = text.sceneCount(position, manifest.scenes.length);
      generatedNote.hidden = !scene.generated;
      plan?.setCurrent(scene.id);
      announcer.textContent = scene.generated
        ? `${text.nowShowing(scene.title)}. ${text.generated}.`
        : text.nowShowing(scene.title);
      if (window.location.hash !== `#${scene.id}`) {
        window.history.replaceState(null, '', `#${scene.id}`);
      }
    },
    sceneFailed: (scene) => {
      failedScene = scene;
      errorText.textContent = text.sceneFailed(scene.title);
      sceneError.hidden = false;
    },
    edgeLinks: (links) => {
      edgeLeft.replaceChildren(...links.filter((link) => link.side === 'left').map(edgeChip));
      edgeRight.replaceChildren(...links.filter((link) => link.side === 'right').map(edgeChip));
    },
    galleryToggled: (state) => {
      scenesButton.setAttribute('aria-expanded', String(state.open));
      stageBox.classList.toggle('stage--list-open', state.open);
      stageBox.classList.toggle('stage--list-covers', state.open && state.covers);
      stageBox.style.setProperty('--list-height', `${state.height}px`);
      if (state.hadFocus) {
        scenesButton.focus();
      }
    },
    motionToggled: (enabled) => {
      motion.setAttribute('aria-pressed', String(enabled));
      const label = enabled ? text.motionOff : text.motionOn;
      motion.setAttribute('aria-label', label);
      motion.title = label;
    },
    notice: (message) => {
      notice.textContent = message;
      notice.hidden = false;
      window.clearTimeout(noticeTimer);
      noticeTimer = window.setTimeout(() => {
        notice.hidden = true;
      }, NOTICE_MS);
    },
    announce: (message) => {
      announcer.textContent = message;
    },
  });

  scenesButton.addEventListener('click', () => stage.toggleGallery());
  zoomIn.addEventListener('click', () => stage.zoomIn());
  zoomOut.addEventListener('click', () => stage.zoomOut());
  motion.addEventListener('click', () => void stage.toggleMotion());
  errorRetry.addEventListener('click', () => {
    if (failedScene !== null) {
      void stage.goTo(failedScene.id);
    }
  });
  fullscreen.addEventListener('click', () => {
    if (document.fullscreenElement === null) {
      void app.requestFullscreen();
    } else {
      void document.exitFullscreen();
    }
  });
  document.addEventListener('fullscreenchange', () => {
    const active = document.fullscreenElement !== null;
    const label = active ? text.fullscreenExit : text.fullscreenEnter;
    fullscreen.replaceChildren(html(active ? ICONS.compress : ICONS.expand));
    fullscreen.setAttribute('aria-label', label);
    fullscreen.title = label;
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      stage.closeCard();
      stage.closeGallery();
      plan?.closeFromKeyboard();
    }
  });
  window.addEventListener('hashchange', () => {
    void stage.goTo(sceneFromHash(manifest, window.location.hash).id);
  });
  void stage.motionAvailable().then((available) => {
    motion.hidden = !available;
  });
  void stage.goTo(sceneFromHash(manifest, window.location.hash).id);
}

async function boot(): Promise<void> {
  const early = strings(browserLocale(navigator.languages));
  requireElement<HTMLParagraphElement>('boot-text').textContent = early.loading;

  let data: unknown;
  try {
    const response = await fetch('./tour.json', { cache: 'no-cache' });
    if (!response.ok) {
      throw new Error(`tour.json: HTTP ${response.status}`);
    }
    data = await response.json();
  } catch (error) {
    if (error instanceof SyntaxError) {
      showFatal(early.tourInvalid, `tour.json: ${error.message}`, early, false);
    } else {
      showFatal(early.tourMissing, early.tourMissingHint, early, true);
    }
    return;
  }

  let manifest: TourManifest;
  try {
    manifest = validateManifest(data);
  } catch (error) {
    if (!(error instanceof ManifestError)) {
      throw error;
    }
    showFatal(early.tourInvalid, error.message, early, false);
    return;
  }

  try {
    startTour(manifest);
  } catch (error) {
    if (!(error instanceof WebGLMissingError)) {
      throw error;
    }
    const text = strings(manifest.locale);
    showFatal(manifest.title, text.webglMissing, text, false);
  }
}

void boot();
