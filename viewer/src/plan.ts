/**
 * The floor plan as a map: the plan image with one button per scene that has a plan position.
 *
 * This is a small DOM overlay rather than Photo Sphere Viewer's map plugin. The plugin draws
 * its hotspots on a canvas, so they cannot take keyboard focus or carry a name for screen
 * readers, and it turns and centres the map on the current panorama, which suits one big
 * panorama better than a plan with a handful of rooms. Here every marker is a real <button>
 * placed in percent of the plan, so the plan scales freely and the markers stay on their spot.
 *
 * The plan is open from the start on wide screens and closed on phones, where it would cover
 * a large share of the view; choosing a room on a phone closes it again.
 */

import { el, html } from './dom';
import type { Strings } from './i18n';
import { ICONS } from './icons';
import type { TourManifest } from './manifest';

/** Matches the phone breakpoint of styles.css. */
const NARROW = '(max-width: 640px)';

export interface PlanMarker {
  readonly sceneId: string;
  readonly title: string;
  /** Position in pixels of the plan image. */
  readonly x: number;
  readonly y: number;
  /** The same position in percent of the plan's width and height, for CSS. */
  readonly left: number;
  readonly top: number;
}

export interface MarkerState {
  readonly sceneId: string;
  readonly current: boolean;
  readonly label: string;
}

/** One marker per scene with a plan position, in tour order; none without a plan. */
export function planMarkers(manifest: TourManifest): PlanMarker[] {
  const plan = manifest.plan;
  if (plan === null) {
    return [];
  }
  return manifest.scenes.flatMap((scene) => {
    if (scene.plan_position === null) {
      return [];
    }
    const [fx, fy] = scene.plan_position;
    return [
      {
        sceneId: scene.id,
        title: scene.title,
        x: fx * plan.width,
        y: fy * plan.height,
        left: fx * 100,
        top: fy * 100,
      },
    ];
  });
}

/** Which marker is the current scene, and the name each one is announced with. */
export function markerStates(
  markers: readonly PlanMarker[],
  currentSceneId: string | null,
  text: Strings,
): MarkerState[] {
  return markers.map((marker) => {
    const current = marker.sceneId === currentSceneId;
    return {
      sceneId: marker.sceneId,
      current,
      label: current ? text.planHere(marker.title) : text.goTo(marker.title),
    };
  });
}

export class PlanMap {
  /** The toggle and the panel; placed in the stage by the page. */
  readonly element: HTMLElement;
  private readonly toggle: HTMLButtonElement;
  private readonly panel: HTMLElement;
  private readonly markers: readonly PlanMarker[];
  private readonly buttons = new Map<string, HTMLButtonElement>();
  private current: string | null = null;
  private open = false;

  constructor(
    manifest: TourManifest,
    private readonly text: Strings,
    private readonly select: (sceneId: string) => void,
  ) {
    const plan = manifest.plan;
    if (plan === null) {
      throw new Error('the tour has no floor plan');
    }
    this.markers = planMarkers(manifest);
    this.toggle = el(
      'button',
      { type: 'button', class: 'tool tool--plan', 'aria-controls': 'plan-panel' },
      html(ICONS.map),
    );
    const map = el(
      'div',
      { class: 'plan__map' },
      el('img', {
        class: 'plan__image',
        src: plan.image,
        alt: text.plan,
        width: String(plan.width),
        height: String(plan.height),
        decoding: 'async',
        draggable: 'false',
      }),
    );
    map.style.setProperty('--plan-aspect', String(plan.width / plan.height));
    for (const marker of this.markers) {
      const side =
        marker.left > 65 ? ' plan__marker--end' : marker.left < 35 ? ' plan__marker--start' : '';
      const button = el(
        'button',
        { type: 'button', class: `plan__marker${side}` },
        el('span', { class: 'plan__dot', 'aria-hidden': 'true' }),
        el('span', { class: 'plan__name', 'aria-hidden': 'true' }, marker.title),
      );
      button.style.left = `${marker.left}%`;
      button.style.top = `${marker.top}%`;
      button.addEventListener('click', () => {
        if (window.matchMedia(NARROW).matches) {
          this.setOpen(false);
        }
        this.select(marker.sceneId);
      });
      this.buttons.set(marker.sceneId, button);
      map.append(button);
    }
    this.panel = el(
      'section',
      { id: 'plan-panel', class: 'plan__panel', 'aria-label': text.plan },
      map,
    );
    this.element = el('div', { class: 'plan' }, this.toggle, this.panel);
    this.toggle.addEventListener('click', () => this.setOpen(!this.open));
    this.setOpen(!window.matchMedia(NARROW).matches);
    this.render();
  }

  /** Highlight the scene on screen (null while none is). */
  setCurrent(sceneId: string | null): void {
    this.current = sceneId;
    this.render();
  }

  /** Close the plan when keyboard focus is inside it, and give focus back to its toggle. */
  closeFromKeyboard(): void {
    if (!this.open || !this.element.contains(document.activeElement)) {
      return;
    }
    this.setOpen(false);
    this.toggle.focus();
  }

  private setOpen(open: boolean): void {
    this.open = open;
    this.panel.hidden = !open;
    const label = open ? this.text.planHide : this.text.planShow;
    this.toggle.setAttribute('aria-expanded', String(open));
    this.toggle.setAttribute('aria-label', label);
    this.toggle.title = label;
  }

  private render(): void {
    for (const state of markerStates(this.markers, this.current, this.text)) {
      const button = this.buttons.get(state.sceneId);
      if (button === undefined) {
        continue;
      }
      button.classList.toggle('plan__marker--current', state.current);
      button.setAttribute('aria-label', state.label);
      button.title = state.label;
      if (state.current) {
        button.setAttribute('aria-current', 'location');
      } else {
        button.removeAttribute('aria-current');
      }
    }
  }
}
