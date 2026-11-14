/**
 * Which previews this deployment serves, and until when.
 *
 * previews.json maps a preview token to the end of its life in epoch seconds. The copy in
 * the repository lists the sample's preview; staylens.provision.edge writes the real list
 * into the deploy directory from the registry at every deploy. The Worker therefore keeps
 * the date a preview page announces by itself: the page stops being served at that moment,
 * whether or not a later deploy has deleted its files yet.
 */

import bundled from "./previews.json";

export type PreviewList = Readonly<Record<string, number>>;

export const PREVIEWS: PreviewList = bundled;

/**
 * True while a preview may be served: the list names it and its end has not come. A
 * directory in the assets that the list does not name is not served.
 */
export function previewServed(list: PreviewList, token: string, nowMs: number): boolean {
  const until = Object.hasOwn(list, token) ? list[token] : undefined;
  return until !== undefined && nowMs < until * 1000;
}
