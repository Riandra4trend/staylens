/**
 * The call-to-action: one entry per contact field that is present, in a fixed order of
 * preference. The first entry is the primary button and carries the tour's own label
 * ("Book this stay"); a tour without any contact field has no call-to-action at all.
 */

import type { TourContact } from './manifest';

export type ContactKind = 'booking' | 'whatsapp' | 'email' | 'website';

export interface ContactAction {
  readonly kind: ContactKind;
  readonly href: string;
  /** Opens in a new tab (everything except mailto:). */
  readonly external: boolean;
}

export function contactActions(contact: TourContact): ContactAction[] {
  const actions: ContactAction[] = [];
  if (contact.booking_url !== null) {
    actions.push({ kind: 'booking', href: contact.booking_url, external: true });
  }
  if (contact.whatsapp !== null) {
    actions.push({ kind: 'whatsapp', href: `https://wa.me/${contact.whatsapp}`, external: true });
  }
  if (contact.email !== null) {
    // encodeURI keeps "@" readable and still neutralises "?" tricks such as "?bcc=".
    const address = encodeURI(contact.email).replace(/[?&#]/g, encodeURIComponent);
    actions.push({ kind: 'email', href: `mailto:${address}`, external: false });
  }
  if (contact.website !== null) {
    actions.push({ kind: 'website', href: contact.website, external: true });
  }
  return actions;
}
