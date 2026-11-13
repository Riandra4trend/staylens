/**
 * Response header policy, kept pure so it is testable without a Worker runtime.
 *
 * The Content-Security-Policy admits only the site's own origin. What it opens up is what
 * the tour viewer and the preview page need: inline styles (the panorama library positions
 * its elements through style attributes and the preview page ships a <style> block),
 * blob: and data: images (WebGL textures and inline icons), WebAssembly compilation and
 * blob: workers (image decoding), same-origin video, and same-origin frames (the preview
 * page embeds its tour in an <iframe>).
 *
 * Framing: preview pages may only be framed by their own origin. Purchased tours carry no
 * frame-ancestors restriction, because owners embed their tour in their own website.
 */

import type { CachePolicy, Scope } from "./routing";

export const ALLOWED_METHODS = "GET, HEAD";

const CSP_BASE = [
  "default-src 'self'",
  "script-src 'self' 'wasm-unsafe-eval'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "media-src 'self' blob:",
  "font-src 'self' data:",
  "connect-src 'self' data: blob:",
  "worker-src 'self' blob:",
  "frame-src 'self'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
];

// no-transform: the files are served exactly as built. Without it Cloudflare rewrites HTML
// on zones that have such features on (it injects the Web Analytics beacon, which the
// Content-Security-Policy then blocks, and can obfuscate mailto links or defer scripts).
const CACHE_CONTROL: Record<CachePolicy, string> = {
  immutable: "public, max-age=31536000, immutable, no-transform",
  short: "public, max-age=60, must-revalidate, no-transform",
  default: "public, max-age=3600, no-transform",
};

export function contentSecurityPolicy(scope: Scope): string {
  const directives = scope === "preview" ? [...CSP_BASE, "frame-ancestors 'self'"] : CSP_BASE;
  return directives.join("; ");
}

/** Headers set on every response served from the assets binding. */
export function assetHeaders(scope: Scope, cache: CachePolicy): Record<string, string> {
  const headers: Record<string, string> = {
    "Cache-Control": CACHE_CONTROL[cache],
    "Content-Security-Policy": contentSecurityPolicy(scope),
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
  };
  if (scope === "preview") {
    headers["X-Robots-Tag"] = "noindex";
    headers["X-Frame-Options"] = "SAMEORIGIN";
  }
  return headers;
}

/** Headers of the Worker's own pages (404, 405, redirects): never cached, never indexed. */
export function errorHeaders(): Record<string, string> {
  return {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "Content-Type": "text/html; charset=utf-8",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex",
  };
}

/**
 * Request headers handed on to the assets binding: revalidation only. Range and If-Range
 * are answered by the Worker itself (range.ts), and Accept-Encoding stays behind so the
 * binding always returns the plain bytes a range can be cut from; compression towards
 * the visitor is applied by Cloudflare's edge after the Worker.
 */
export const FORWARDED_REQUEST_HEADERS = ["accept", "if-modified-since", "if-none-match"] as const;
