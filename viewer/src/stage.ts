/**
 * The panorama stage: Photo Sphere Viewer v5 and the tour behaviour built on top of it.
 *
 * Plugins: virtual-tour (scene graph, link arrows, preloading of neighbours), markers (info
 * hotspots and their cards), gallery (the scene list with thumbnails), autorotate (the idle
 * look-around) and gyroscope (device motion). Design decisions:
 *
 * - View lock. Partial scenes (ordinary photos) must never show the empty sphere around the
 *   picture. The visible-range plugin only keeps the view centre inside "range minus half the
 *   field of view", which leaves empty wedges at the corners of a pitched view, so the lock
 *   is done here with the exact maths of geometry.ts, on the same viewer events the plugin
 *   uses (before-rotate, before-animate, position-updated, zoom-updated). The zoom range
 *   (`minFov` / `maxFov`) is recomputed per scene and whenever the viewport changes shape.
 * - Keyboard control is implemented here, not by the viewer. The viewer's own arrow keys set
 *   the camera rolling and any correction by the lock stops that roll, so at the edge of a
 *   photo "up" would move one frame and stall instead of sliding along the edge. Here the
 *   held keys move the view a little every frame through `rotate()`, which the lock shapes.
 * - Scene changes fade through the background colour instead of cross-fading two panoramas:
 *   two scenes have different view limits and zoom ranges, and a cross-fade would have to
 *   show one of them outside its limits. The limits switch while the stage is dark.
 * - Link arrows and hotspots are real <button>s placed in the scene (2D render mode). They
 *   carry Photo Sphere Viewer's "capture events" class, so the viewer leaves their pointer
 *   events alone and one native click handler serves mouse, touch and keyboard alike.
 * - Links that are outside the current view are reported to the page (`edgeLinks`), which
 *   shows them as chips on the matching side: on a portrait phone the view is much narrower
 *   than the photo, and the way onwards must not depend on finding an arrow by panning.
 *   The in-scene arrow of such a link is hidden, so it cannot take keyboard focus off screen.
 * - The idle look-around is started by a timer here rather than by the autorotate plugin's
 *   own idle detection, because it must also stay off while a hotspot card or the scene list
 *   is open and must stop on wheel zoom, which the plugin does not treat as interaction.
 *   Partial scenes sweep between two keypoints inside the lock; full spheres rotate slowly.
 * - The tour plugin runs in "server" data mode with a synchronous `getNode`, because that is
 *   the mode in which the first scene is loaded by an explicit call whose promise we hold
 *   (client mode loads it internally and drops the promise, so a failed image would surface
 *   as an unhandled rejection instead of the error state).
 * - The scene list's open state is read from its panel's class, not from the gallery
 *   plugin's events: the plugin closes the panel without an event when an item is chosen.
 */

import { AutorotatePlugin } from '@photo-sphere-viewer/autorotate-plugin';
import {
  CONSTANTS,
  EquirectangularAdapter,
  Viewer,
  events,
  type Position,
} from '@photo-sphere-viewer/core';
import { GalleryPlugin } from '@photo-sphere-viewer/gallery-plugin';
import {
  GyroscopePlugin,
  events as gyroscopeEvents,
} from '@photo-sphere-viewer/gyroscope-plugin';
import { MarkersPlugin, type MarkerConfig } from '@photo-sphere-viewer/markers-plugin';
import {
  VirtualTourPlugin,
  type VirtualTourLink,
  type VirtualTourNode,
} from '@photo-sphere-viewer/virtual-tour-plugin';

import { el, escapeHtml, html, prefersReducedMotion } from './dom';
import {
  clamp,
  clampView,
  degToRad,
  fovToZoomLevel,
  limitsFromRanges,
  lookRoom,
  normalizeYaw,
  radToDeg,
  sideOfView,
  zoomLevelToFov,
  zoomLimits,
  type ViewLimits,
  type ZoomLimits,
} from './geometry';
import { ICONS } from './icons';
import type { Strings } from './i18n';
import type { ManifestScene, TourHotspot, TourLink, TourManifest } from './manifest';

const FADE_MS = 220;
const FIRST_LOOK_MS = 2500;
const RESUME_LOOK_MS = 15000;
const PARTIAL_LOOK_SPEED = '0.35rpm';
const FULL_LOOK_SPEED = '0.8rpm';
/** The look-around sweeps at most this far from the centre, and not at all below the minimum. */
const LOOK_MAX_YAW = 18;
const LOOK_MAX_PITCH = 3;
const LOOK_MIN_YAW = 1;
const LOOK_PAUSE_MS = 700;
const ZOOM_STEP = 20;
/** Held arrow keys turn the view by this share of its field of view per second. */
const KEY_TURN_PER_FOV = 0.9;
const KEY_MIN_TURN = 12;
const KEY_RAMP_S = 0.25;
/** Held zoom keys cross the whole zoom range in about two seconds. */
const KEY_ZOOM_RATE = 55;
const ARROW_SIZE = 56;
const HOTSPOT_SIZE = 44;
const EPSILON_DEG = 1e-4;

type HeldKey = 'left' | 'right' | 'up' | 'down' | 'in' | 'out';

const KEYS: Readonly<Record<string, HeldKey>> = {
  ArrowLeft: 'left',
  ArrowRight: 'right',
  ArrowUp: 'up',
  ArrowDown: 'down',
  '+': 'in',
  '=': 'in',
  PageUp: 'in',
  '-': 'out',
  _: 'out',
  PageDown: 'out',
};

export interface EdgeLink {
  readonly sceneId: string;
  readonly label: string;
  readonly side: 'left' | 'right';
}

export interface GalleryState {
  readonly open: boolean;
  /** The list covers the whole stage (narrow screens) instead of a strip at the bottom. */
  readonly covers: boolean;
  readonly height: number;
  /** Keyboard focus was inside the list when it closed and needs a new home. */
  readonly hadFocus: boolean;
}

export interface StageHooks {
  sceneLoading(scene: ManifestScene): void;
  sceneShown(scene: ManifestScene): void;
  sceneFailed(scene: ManifestScene): void;
  edgeLinks(links: readonly EdgeLink[]): void;
  galleryToggled(state: GalleryState): void;
  motionToggled(enabled: boolean): void;
  notice(message: string): void;
  announce(message: string): void;
}

/** The browser has no WebGL 2, which Photo Sphere Viewer needs. */
export class WebGLMissingError extends Error {}

interface ArrowData {
  readonly label: string;
  readonly direction: 'left' | 'right' | 'ahead';
}

interface OpenCard {
  readonly markerId: string;
  readonly button: HTMLButtonElement;
}

/**
 * `viewer.dynamics` is not part of the published typings. It is what the official
 * visible-range plugin calls to put the camera back inside its range, and the only way to do
 * so while the gyroscope plugin cancels ordinary `rotate()` calls.
 */
interface ViewerInternals {
  readonly dynamics: { readonly position: { setValue(position: Position): boolean } };
}

function toRadians(view: { yaw: number; pitch: number }): Position {
  return { yaw: degToRad(((view.yaw % 360) + 360) % 360), pitch: degToRad(view.pitch) };
}

export class Stage {
  private readonly viewer: Viewer;
  private readonly tour: VirtualTourPlugin;
  private readonly markers: MarkersPlugin;
  private readonly gallery: GalleryPlugin;
  private readonly autorotate: AutorotatePlugin;
  private readonly gyroscope: GyroscopePlugin;
  private readonly scenes: Map<string, ManifestScene>;
  private readonly base: URL;
  private readonly arrows = new Map<string, HTMLButtonElement>();
  private readonly held = new Set<HeldKey>();

  private limits: ViewLimits = { yaw: null, pitch: null };
  private zoomRange: ZoomLimits = { minFov: 30, maxFov: 90, defaultFov: 65 };
  private shown: ManifestScene | null = null;
  private pending: ManifestScene | null = null;
  private failed: ManifestScene | null = null;
  private switching = false;
  private navigation = 0;
  private card: OpenCard | null = null;
  private listOpen = false;
  private edgeKey = '';
  private edgeFrame = 0;
  private keyRamp = 0;
  private rezooming = false;
  private lookTimer = 0;
  private lastInput = performance.now();
  private userActed = false;

  constructor(
    private readonly host: HTMLElement,
    private readonly manifest: TourManifest,
    private readonly text: Strings,
    private readonly hooks: StageHooks,
  ) {
    if (document.createElement('canvas').getContext('webgl2') === null) {
      throw new WebGLMissingError('WebGL 2 is not available');
    }
    this.base = new URL('./tour.json', document.baseURI);
    this.scenes = new Map(manifest.scenes.map((scene) => [scene.id, scene]));
    host.classList.add('is-switching');

    this.viewer = new Viewer({
      container: host,
      adapter: [EquirectangularAdapter, { useXmpData: false }],
      navbar: false,
      keyboard: false,
      canvasBackground: manifest.branding.background_color,
      loadingTxt: text.loadingScene,
      lang: { loading: text.loadingScene, webglError: text.webglMissing },
      plugins: [
        [AutorotatePlugin, { autostartDelay: null, autostartOnIdle: false }],
        [MarkersPlugin, {}],
        [GalleryPlugin, { thumbnailSize: { width: 176, height: 110 } }],
        [GyroscopePlugin, { roll: false, moveMode: 'smooth' }],
        [
          VirtualTourPlugin,
          {
            dataMode: 'server',
            positionMode: 'manual',
            renderMode: '2d',
            getNode: (id: string) => this.node(id),
            preload: true,
            showLinkTooltip: false,
            transitionOptions: { showLoader: true, effect: 'none', rotation: false },
            arrowStyle: {
              element: (link: VirtualTourLink) => this.arrowElement(link),
              size: { width: ARROW_SIZE, height: ARROW_SIZE },
            },
          },
        ],
      ],
    });
    this.tour = this.viewer.getPlugin<VirtualTourPlugin>(VirtualTourPlugin);
    this.markers = this.viewer.getPlugin<MarkersPlugin>(MarkersPlugin);
    this.gallery = this.viewer.getPlugin<GalleryPlugin>(GalleryPlugin);
    this.autorotate = this.viewer.getPlugin<AutorotatePlugin>(AutorotatePlugin);
    this.gyroscope = this.viewer.getPlugin<GyroscopePlugin>(GyroscopePlugin);

    this.wireViewLock();
    this.wireGallery();
    this.wireInput();
    this.gyroscope.addEventListener(gyroscopeEvents.GyroscopeUpdatedEvent.type, (event) => {
      this.hooks.motionToggled(event.gyroscopeEnabled);
      this.scheduleLook();
    });
    this.viewer.addEventListener(events.ClickEvent.type, () => this.closeCard());
    document.addEventListener('visibilitychange', () => this.scheduleLook());
  }

  /** Show a scene. Resolves when it is on screen, has failed, or was overtaken by a newer call. */
  async goTo(sceneId: string): Promise<void> {
    const scene = this.scenes.get(sceneId);
    if (scene === undefined) {
      return;
    }
    this.closeGallery();
    if (this.shown === scene && this.failed === null && !this.switching) {
      return;
    }
    const ticket = ++this.navigation;
    const recovering = this.failed !== null;
    this.closeCard();
    this.stopLook();
    this.failed = null;
    this.switching = true;
    this.hooks.sceneLoading(scene);
    this.hooks.edgeLinks([]);
    this.edgeKey = '';
    this.host.classList.add('is-switching');
    if (this.shown !== null && !prefersReducedMotion()) {
      // Executor form on purpose: Promise.withResolvers is missing on phones before 2024.
      await new Promise((resolve) => window.setTimeout(resolve, FADE_MS));
      if (ticket !== this.navigation) {
        return;
      }
    }
    this.pending = scene;
    this.arrows.clear();
    try {
      // After a failed load the plugin still believes the previous scene is current but has
      // already removed its arrows and markers, so every scene is reloaded from scratch.
      const completed = await this.tour.setCurrentNode(scene.id, { forceUpdate: recovering });
      if (!completed || ticket !== this.navigation) {
        return;
      }
    } catch {
      // Photo Sphere Viewer has logged the cause; the page shows the error state with a retry.
      if (ticket !== this.navigation) {
        return;
      }
      this.viewer.hideError();
      this.switching = false;
      this.failed = scene;
      this.hooks.sceneFailed(scene);
      return;
    }
    this.switching = false;
    this.shown = scene;
    this.host.classList.remove('is-switching');
    this.markActiveItem(scene);
    this.hooks.sceneShown(scene);
    this.refreshEdgeLinks();
    this.scheduleLook();
  }

  zoomIn(): void {
    this.noteInput();
    this.viewer.zoomIn(ZOOM_STEP);
  }

  zoomOut(): void {
    this.noteInput();
    this.viewer.zoomOut(ZOOM_STEP);
  }

  toggleGallery(): void {
    this.gallery.toggle();
  }

  closeGallery(): void {
    if (this.gallery.isVisible()) {
      this.gallery.hide();
    }
  }

  /** Device-motion control exists on this device (a phone or tablet with orientation sensors). */
  async motionAvailable(): Promise<boolean> {
    if (!window.matchMedia('(pointer: coarse)').matches) {
      return false;
    }
    return this.gyroscope.isSupported();
  }

  async toggleMotion(): Promise<void> {
    if (this.gyroscope.isEnabled()) {
      this.gyroscope.stop();
      return;
    }
    this.stopLook();
    try {
      await this.gyroscope.start();
    } catch {
      // The plugin rejects without a value when the sensor is missing or permission is refused.
      this.hooks.notice(this.text.motionDenied);
    }
  }

  closeCard(): void {
    if (this.card === null) {
      return;
    }
    const { markerId, button } = this.card;
    this.card = null;
    this.host.classList.remove('has-card');
    button.setAttribute('aria-expanded', 'false');
    if (this.markers.getMarkers().some((marker) => marker.id === markerId)) {
      this.markers.hideMarkerTooltip(markerId);
    }
    this.scheduleLook();
  }

  // ------------------------------------------------------------------ scenes

  private asset(relative: string): string {
    return new URL(relative, this.base).href;
  }

  private node(sceneId: string): VirtualTourNode {
    const scene = this.scenes.get(sceneId);
    if (scene === undefined) {
      throw new Error(`unknown scene "${sceneId}"`);
    }
    const pano = scene.pano;
    return {
      id: scene.id,
      panorama: this.asset(scene.image),
      panoData: {
        isEquirectangular: true,
        fullWidth: pano.full_width,
        fullHeight: pano.full_height,
        croppedWidth: pano.cropped_width,
        croppedHeight: pano.cropped_height,
        croppedX: pano.cropped_x,
        croppedY: pano.cropped_y,
      },
      links: scene.links.map((link) => ({
        nodeId: link.to,
        position: toRadians(link),
        data: this.arrowData(scene, link),
      })),
      markers: scene.hotspots.map((hotspot, index) => this.hotspotMarker(hotspot, index)),
    };
  }

  private arrowData(scene: ManifestScene, link: TourLink): ArrowData {
    const label = link.label ?? this.scenes.get(link.to)?.title ?? link.to;
    // In a photo the arrows read as "onwards to the left / right"; on a full sphere an arrow
    // marks a spot to walk to, so it points ahead.
    const turn = normalizeYaw(link.yaw - scene.initial_yaw);
    const sideways = scene.yaw_range !== null && Math.abs(turn) >= 8;
    return { label, direction: sideways ? (turn > 0 ? 'right' : 'left') : 'ahead' };
  }

  private arrowElement(link: VirtualTourLink): HTMLElement {
    const data = link.data as ArrowData;
    const button = el(
      'button',
      {
        type: 'button',
        class: `tour-arrow tour-arrow--${data.direction} ${CONSTANTS.CAPTURE_EVENTS_CLASS}`,
        'aria-label': this.text.goTo(data.label),
      },
      html(ICONS.arrowUp, 'tour-arrow__icon'),
      el('span', { class: 'tour-arrow__label', 'aria-hidden': 'true' }, data.label),
    );
    button.addEventListener('click', () => void this.goTo(link.nodeId));
    this.arrows.set(link.nodeId, button);
    return button;
  }

  private hotspotMarker(hotspot: TourHotspot, index: number): MarkerConfig {
    const markerId = `hotspot-${index}`;
    const button = el(
      'button',
      {
        type: 'button',
        class: `hotspot ${CONSTANTS.CAPTURE_EVENTS_CLASS}`,
        'aria-label': this.text.info(hotspot.title),
        'aria-expanded': 'false',
      },
      html(ICONS.info, 'hotspot__icon'),
    );
    button.addEventListener('click', () => this.toggleCard(markerId, hotspot, button));
    const body = hotspot.text === null ? '' : `<p>${escapeHtml(hotspot.text)}</p>`;
    return {
      id: markerId,
      element: button,
      size: { width: HOTSPOT_SIZE, height: HOTSPOT_SIZE },
      position: toRadians(hotspot),
      anchor: 'center center',
      hideList: true,
      tooltip: {
        content: `<strong>${escapeHtml(hotspot.title)}</strong>${body}`,
        position: 'top center',
        className: 'hotspot-card',
        trigger: 'click',
      },
    };
  }

  private toggleCard(markerId: string, hotspot: TourHotspot, button: HTMLButtonElement): void {
    if (this.card?.markerId === markerId) {
      this.closeCard();
      return;
    }
    this.closeCard();
    this.stopLook();
    this.markers.showMarkerTooltip(markerId);
    button.setAttribute('aria-expanded', 'true');
    this.card = { markerId, button };
    this.host.classList.add('has-card');
    this.hooks.announce(
      hotspot.text === null ? hotspot.title : `${hotspot.title}. ${hotspot.text}`,
    );
  }

  // ------------------------------------------------------------------ view lock and zoom

  private viewState(): { vFov: number; aspect: number } {
    const size = this.viewer.getSize();
    const aspect = size.width > 0 && size.height > 0 ? size.width / size.height : 1;
    return { vFov: this.viewer.state.vFov, aspect };
  }

  /** `position` moved to the closest place where the whole view lies inside the scene. */
  private lock(position: Position, zoomLevel?: number): Position {
    if (this.limits.yaw === null && this.limits.pitch === null) {
      return position;
    }
    const { vFov, aspect } = this.viewState();
    const fov = zoomLevel === undefined ? vFov : zoomLevelToFov(zoomLevel, this.zoomRange);
    const view = { yaw: radToDeg(position.yaw), pitch: radToDeg(position.pitch) };
    return toRadians(clampView(view, fov, aspect, this.limits));
  }

  private relock(): void {
    if (this.rezooming) {
      return;
    }
    const now = this.viewer.getPosition();
    const fixed = this.lock(now);
    const yawOff = Math.abs(normalizeYaw(radToDeg(fixed.yaw - now.yaw)));
    const pitchOff = Math.abs(radToDeg(fixed.pitch - now.pitch));
    if (yawOff > EPSILON_DEG || pitchOff > EPSILON_DEG) {
      (this.viewer as unknown as ViewerInternals).dynamics.position.setValue(fixed);
    }
  }

  private applyZoomRange(mode: 'opening' | 'keep'): void {
    const { vFov, aspect } = this.viewState();
    const range = zoomLimits(this.limits, aspect);
    const fov = mode === 'opening' ? range.defaultFov : clamp(vFov, range.minFov, range.maxFov);
    this.zoomRange = range;
    // Photo Sphere Viewer applies the two options one after the other and recomputes the
    // zoom level in between, dividing by (maxFov - minFov): the order keeps that positive,
    // and the lock waits until both are in place and the wanted zoom is set.
    this.rezooming = true;
    this.viewer.setOptions(
      range.minFov >= (this.viewer.config.maxFov ?? range.maxFov)
        ? { maxFov: range.maxFov, minFov: range.minFov }
        : { minFov: range.minFov, maxFov: range.maxFov },
    );
    // The viewer recomputes its field of view only when the zoom *level* changes, and the
    // same level can stand for different fields of view under the old and the new range.
    const level = fovToZoomLevel(fov, range);
    this.viewer.zoom(level < 50 ? 100 : 0);
    this.viewer.zoom(level);
    this.rezooming = false;
    this.relock();
  }

  private wireViewLock(): void {
    this.viewer.addEventListener(events.PanoramaLoadedEvent.type, () => {
      const scene = this.pending;
      if (scene === null) {
        return;
      }
      this.limits = limitsFromRanges(scene.yaw_range, scene.pitch_range);
      this.applyZoomRange('opening');
      this.viewer.rotate(toRadians({ yaw: scene.initial_yaw, pitch: scene.initial_pitch }));
    });
    this.viewer.addEventListener(events.BeforeRotateEvent.type, (event) => {
      event.position = this.lock(event.position);
    });
    this.viewer.addEventListener(events.BeforeAnimateEvent.type, (event) => {
      if (event.position !== undefined) {
        event.position = this.lock(event.position, event.zoomLevel);
      }
    });
    this.viewer.addEventListener(events.PositionUpdatedEvent.type, () => {
      this.relock();
      this.refreshEdgeLinks();
    });
    this.viewer.addEventListener(events.ZoomUpdatedEvent.type, () => {
      this.relock();
      this.refreshEdgeLinks();
    });
    this.viewer.addEventListener(events.SizeUpdatedEvent.type, () => {
      if (this.shown === null && this.pending === null) {
        return;
      }
      this.applyZoomRange('keep');
      this.relock();
      this.refreshEdgeLinks();
    });
  }

  private refreshEdgeLinks(): void {
    if (this.edgeFrame !== 0) {
      return;
    }
    this.edgeFrame = window.requestAnimationFrame(() => {
      this.edgeFrame = 0;
      const scene = this.shown;
      if (scene === null || this.switching) {
        return;
      }
      const { vFov, aspect } = this.viewState();
      const now = this.viewer.getPosition();
      const view = { yaw: radToDeg(now.yaw), pitch: radToDeg(now.pitch) };
      const links: EdgeLink[] = [];
      for (const link of scene.links) {
        const side = sideOfView(view, link, vFov, aspect);
        const arrow = this.arrows.get(link.to);
        if (arrow !== undefined) {
          arrow.style.visibility = side === 'visible' ? '' : 'hidden';
        }
        if (side !== 'visible') {
          links.push({ sceneId: link.to, label: this.arrowData(scene, link).label, side });
        }
      }
      const key = links.map((link) => `${link.side}:${link.sceneId}`).join('|');
      if (key !== this.edgeKey) {
        this.edgeKey = key;
        this.hooks.edgeLinks(links);
      }
    });
  }

  // ------------------------------------------------------------------ scene list

  private wireGallery(): void {
    const scenes = this.manifest.scenes;
    this.gallery.setItems(
      scenes.map((scene) => ({
        id: scene.id,
        panorama: this.asset(scene.image),
        thumbnail: this.asset(scene.thumb),
        name: escapeHtml(scene.title),
      })),
      (id) => void this.goTo(String(id)),
    );
    const panel = this.host.querySelector<HTMLElement>('.psv-gallery');
    if (panel === null) {
      throw new Error('the gallery plugin did not render its panel');
    }
    // The plugin's markup has no roles or names, and its items stay focusable while the list
    // is off screen; both are put right here.
    panel.setAttribute('role', 'region');
    panel.setAttribute('aria-label', this.text.sceneList);
    panel.inert = true;
    panel.querySelectorAll<HTMLElement>('.psv-gallery-item').forEach((item, index) => {
      const scene = scenes[index];
      if (scene !== undefined) {
        item.setAttribute('role', 'button');
        item.setAttribute(
          'aria-label',
          this.text.sceneItem(scene.title, index + 1, scenes.length),
        );
      }
    });
    panel.querySelectorAll('.psv-gallery-arrow').forEach((arrow) => {
      arrow.setAttribute('aria-hidden', 'true');
    });
    const close = panel.querySelector<HTMLElement>('.psv-panel-close-button');
    if (close !== null) {
      close.setAttribute('role', 'button');
      close.setAttribute('tabindex', '0');
      close.setAttribute('aria-label', this.text.closeScenes);
      close.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          this.gallery.hide();
        }
      });
    }
    const sync = (): void => {
      const open = panel.classList.contains('psv-gallery--open');
      if (open === this.listOpen) {
        return;
      }
      this.listOpen = open;
      const hadFocus = !open && panel.contains(document.activeElement);
      panel.inert = !open;
      if (open) {
        this.closeCard();
        this.stopLook();
        this.held.clear();
      }
      this.hooks.galleryToggled({
        open,
        covers: open && panel.offsetHeight >= this.host.clientHeight - 1,
        height: open ? panel.offsetHeight : 0,
        hadFocus,
      });
      if (!open) {
        this.scheduleLook();
      }
    };
    new MutationObserver(sync).observe(panel, { attributes: true, attributeFilter: ['class'] });
  }

  private markActiveItem(scene: ManifestScene): void {
    this.host.querySelectorAll<HTMLElement>('.psv-gallery-item').forEach((item) => {
      if (item.dataset['psvGalleryItem'] === scene.id) {
        item.setAttribute('aria-current', 'true');
      } else {
        item.removeAttribute('aria-current');
      }
    });
  }

  // ------------------------------------------------------------------ input and idle look-around

  private wireInput(): void {
    const act = (): void => this.noteInput();
    this.host.addEventListener('pointerdown', act, { passive: true });
    this.host.addEventListener('wheel', act, { passive: true });
    this.host.addEventListener('touchstart', act, { passive: true });
    this.host.addEventListener(
      'pointermove',
      (event) => {
        if (event.buttons !== 0 || event.pointerType === 'touch') {
          this.lastInput = performance.now();
        }
      },
      { passive: true },
    );
    window.addEventListener('keydown', (event) => {
      this.noteInput();
      const key = KEYS[event.key];
      if (
        key === undefined ||
        event.ctrlKey ||
        event.metaKey ||
        event.altKey ||
        this.gallery.isVisible()
      ) {
        return;
      }
      this.held.add(key);
      event.preventDefault();
    });
    window.addEventListener('keyup', (event) => {
      const key = KEYS[event.key];
      if (key !== undefined) {
        this.held.delete(key);
      }
      // Releasing Shift turns "+" into "=": the key that went down never comes up by name.
      if (event.key === 'Shift') {
        this.held.delete('in');
        this.held.delete('out');
      }
    });
    window.addEventListener('blur', () => this.held.clear());
    this.viewer.addEventListener(events.BeforeRenderEvent.type, (event) => {
      this.driveKeys(event.elapsed);
    });
  }

  /** Move and zoom the view for the keys that are held down; runs once per frame. */
  private driveKeys(elapsed: number): void {
    if (this.held.size === 0 || this.shown === null || this.switching) {
      this.keyRamp = 0;
      return;
    }
    const seconds = Math.min(elapsed, 50) / 1000;
    this.keyRamp = Math.min(1, this.keyRamp + seconds / KEY_RAMP_S);
    this.lastInput = performance.now();
    const zoom = Number(this.held.has('in')) - Number(this.held.has('out'));
    if (zoom !== 0) {
      this.viewer.zoom(this.viewer.getZoomLevel() + zoom * KEY_ZOOM_RATE * seconds);
    }
    const turn = Number(this.held.has('right')) - Number(this.held.has('left'));
    const tilt = Number(this.held.has('up')) - Number(this.held.has('down'));
    if (turn !== 0 || tilt !== 0) {
      const rate = Math.max(KEY_MIN_TURN, this.viewer.state.vFov * KEY_TURN_PER_FOV);
      const step = rate * this.keyRamp * seconds;
      const now = this.viewer.getPosition();
      this.viewer.rotate(
        toRadians({
          yaw: radToDeg(now.yaw) + turn * step,
          pitch: clamp(radToDeg(now.pitch) + tilt * step, -90, 90),
        }),
      );
    }
  }

  private noteInput(): void {
    this.lastInput = performance.now();
    this.userActed = true;
    if (this.autorotate.isEnabled()) {
      this.autorotate.stop();
    }
    this.scheduleLook();
  }

  private lookDelay(): number {
    return this.userActed ? RESUME_LOOK_MS : FIRST_LOOK_MS;
  }

  private lookAllowed(): boolean {
    return (
      this.manifest.autorotate &&
      !prefersReducedMotion() &&
      this.shown !== null &&
      this.failed === null &&
      !this.switching &&
      this.card === null &&
      !this.gallery.isVisible() &&
      !this.gyroscope.isEnabled() &&
      document.visibilityState === 'visible'
    );
  }

  private stopLook(): void {
    window.clearTimeout(this.lookTimer);
    this.lookTimer = 0;
    if (this.autorotate.isEnabled()) {
      this.autorotate.stop();
    }
  }

  private scheduleLook(wait: number = this.lookDelay()): void {
    window.clearTimeout(this.lookTimer);
    this.lookTimer = 0;
    if (!this.lookAllowed() || this.autorotate.isEnabled()) {
      return;
    }
    this.lookTimer = window.setTimeout(() => this.startLook(), wait);
  }

  private startLook(): void {
    this.lookTimer = 0;
    if (!this.lookAllowed() || this.autorotate.isEnabled()) {
      return;
    }
    const quiet = performance.now() - this.lastInput;
    if (this.userActed && quiet < this.lookDelay()) {
      this.scheduleLook(this.lookDelay() - quiet);
      return;
    }
    if (this.limits.yaw === null) {
      this.autorotate.setKeypoints(null);
      this.autorotate.setOption('autorotateSpeed', FULL_LOOK_SPEED);
    } else {
      const { vFov, aspect } = this.viewState();
      const room = lookRoom(vFov, aspect, this.limits);
      const yaw = Math.min(room.yaw * 0.75, LOOK_MAX_YAW);
      const pitch = Math.min(room.pitch * 0.5, LOOK_MAX_PITCH);
      if (yaw < LOOK_MIN_YAW) {
        // Zoomed out so far that the picture fills the view: there is nothing to sweep.
        return;
      }
      const { centre } = room;
      this.autorotate.setKeypoints([
        {
          position: toRadians({ yaw: centre.yaw - yaw, pitch: centre.pitch + pitch }),
          pause: LOOK_PAUSE_MS,
        },
        {
          position: toRadians({ yaw: centre.yaw + yaw, pitch: centre.pitch - pitch }),
          pause: LOOK_PAUSE_MS,
        },
      ]);
      this.autorotate.setOption('autorotateSpeed', PARTIAL_LOOK_SPEED);
    }
    this.autorotate.start();
  }
}
