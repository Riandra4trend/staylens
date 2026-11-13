import { describe, expect, it } from 'vitest';

import { brandingVariables, contrastRatio, readableTextColor } from '../src/branding';
import { contactActions } from '../src/contact';
import { escapeHtml } from '../src/dom';
import { browserLocale, strings } from '../src/i18n';
import type { TourContact } from '../src/manifest';

const NO_CONTACT: TourContact = {
  cta_label: 'Book this stay',
  booking_url: null,
  whatsapp: null,
  email: null,
  website: null,
};

describe('contactActions', () => {
  it('offers nothing when no contact field is present', () => {
    expect(contactActions(NO_CONTACT)).toEqual([]);
  });

  it('builds one action per field that is present, booking first', () => {
    const actions = contactActions({
      ...NO_CONTACT,
      website: 'https://villa.example',
      booking_url: 'https://villa.example/book?ref=tour',
      whatsapp: '6281234567890',
      email: 'stay@villa.example',
    });
    expect(actions).toEqual([
      { kind: 'booking', href: 'https://villa.example/book?ref=tour', external: true },
      { kind: 'whatsapp', href: 'https://wa.me/6281234567890', external: true },
      { kind: 'email', href: 'mailto:stay@villa.example', external: false },
      { kind: 'website', href: 'https://villa.example', external: true },
    ]);
  });

  it('makes WhatsApp the primary action when there is no booking link', () => {
    const actions = contactActions({ ...NO_CONTACT, whatsapp: '6281234567890', email: 'a@b.co' });
    expect(actions.map((action) => action.kind)).toEqual(['whatsapp', 'email']);
  });

  it('does not let an address add headers to the mailto link', () => {
    const [action] = contactActions({ ...NO_CONTACT, email: 'a@b.co?bcc=x@y.z&subject=hi' });
    expect(action?.href).toBe('mailto:a@b.co%3Fbcc=x@y.z%26subject=hi');
  });
});

describe('branding', () => {
  it('puts dark text on light colours and white text on dark ones', () => {
    expect(readableTextColor('#F59E0B')).toBe('#0b1220');
    expect(readableTextColor('#FFFFFF')).toBe('#0b1220');
    expect(readableTextColor('#0F766E')).toBe('#ffffff');
    expect(readableTextColor('#0B1220')).toBe('#ffffff');
  });

  it('computes WCAG contrast ratios', () => {
    expect(contrastRatio('#000000', '#ffffff')).toBeCloseTo(21, 6);
    expect(contrastRatio('#777777', '#777777')).toBeCloseTo(1, 6);
  });

  it('always reaches AA contrast for text on a brand colour', () => {
    for (const color of ['#0F766E', '#F59E0B', '#808080', '#3366CC', '#C0392B', '#7F8C8D']) {
      expect(contrastRatio(color, readableTextColor(color))).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('exposes the manifest colours as CSS variables', () => {
    const variables = brandingVariables({
      primary_color: '#0F766E',
      accent_color: '#F59E0B',
      background_color: '#FAFAF9',
      logo: null,
    });
    expect(variables['--brand-primary']).toBe('#0F766E');
    expect(variables['--brand-accent']).toBe('#F59E0B');
    expect(variables['--brand-bg']).toBe('#FAFAF9');
    expect(variables['--brand-on-bg']).toBe('#0b1220');
    expect(variables['--brand-on-primary']).toBe('#ffffff');
  });
});

describe('interface strings', () => {
  it('follows the browser language before the manifest is known', () => {
    expect(browserLocale(['id-ID', 'en'])).toBe('id');
    expect(browserLocale(['id'])).toBe('id');
    expect(browserLocale(['en-GB', 'id'])).toBe('en');
    expect(browserLocale(['ida'])).toBe('en');
    expect(browserLocale([])).toBe('en');
  });

  it('has every string in both languages', () => {
    const english = strings('en');
    const indonesian = strings('id');
    expect(Object.keys(indonesian).sort()).toEqual(Object.keys(english).sort());
    expect(indonesian.preview).toBe('Pratinjau');
    expect(english.preview).toBe('Preview');
    expect(english.goTo('Pool')).toBe('Go to Pool');
    expect(indonesian.goTo('Kolam')).toBe('Ke Kolam');
    expect(english.sceneItem('Pool', 2, 7)).toBe('Pool, room 2 of 7');
  });
});

describe('escapeHtml', () => {
  it('neutralises markup in manifest text', () => {
    expect(escapeHtml(`<img src=x onerror="alert('1')"> & more`)).toBe(
      '&lt;img src=x onerror=&quot;alert(&#39;1&#39;)&quot;&gt; &amp; more',
    );
  });
});
