/**
 * Pure routing: Host header + URL path -> what the Worker should do.
 *
 * The assets root holds one directory per tour (`/<slug>/...`) and one per preview page
 * (`/_p/<token>/...`). Which directory a request may read is decided by its host alone:
 * a tour host can only ever produce paths below its own slug, and the previews host only
 * paths below `/_p/<token>`. Slugs cannot start with an underscore, so `_p` (and any other
 * underscore name) is unreachable through a tour host.
 *
 * Paths are decoded once, validated segment by segment and re-encoded. Anything that could
 * step out of the directory (dot segments, encoded slashes, backslashes, double encoding,
 * control characters) is refused instead of being normalised, and so are dot files.
 */

export type Scope = "tour" | "preview";

/** `immutable`: content-hashed viewer assets. `short`: index.html and tour.json. */
export type CachePolicy = "immutable" | "short" | "default";

export type NotFoundReason =
  | "unknown-host"
  | "invalid-slug"
  | "invalid-token"
  | "invalid-path"
  | "previews-root";

export type Decision =
  | {
      kind: "asset";
      scope: Scope;
      /** The slug or the preview token. */
      key: string;
      /** Path inside the assets root, percent-encoded. */
      assetPath: string;
      /** A file that exists exactly when this tour or preview is published. */
      probePath: string;
      cache: CachePolicy;
    }
  | { kind: "redirect"; scope: "preview"; location: string }
  | {
      kind: "not_found";
      reason: NotFoundReason;
      /** True on the previews host, which is never passed through to another origin. */
      previews: boolean;
      /** Set when the host has the shape of a tour host: tells a live tour from a stranger. */
      probePath: string | null;
    };

export interface RoutingConfig {
  /** Tours live at `<slug>.<baseDomain>`. */
  baseDomain: string;
  /** Previews live at `<previewsHost>/<token>/`. */
  previewsHost: string;
}

export const SLUG_MIN = 3;
export const SLUG_MAX = 40;
const SLUG_PATTERN = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

export function isSlug(value: string): boolean {
  return value.length >= SLUG_MIN && value.length <= SLUG_MAX && SLUG_PATTERN.test(value);
}

export function isPreviewToken(value: string): boolean {
  return TOKEN_PATTERN.test(value);
}

/** Lower-case host without port or trailing dot. */
export function normalizeHost(host: string): string {
  let value = host.trim().toLowerCase();
  const colon = value.lastIndexOf(":");
  if (colon !== -1 && /^\d*$/.test(value.slice(colon + 1))) {
    value = value.slice(0, colon);
  }
  return value.endsWith(".") ? value.slice(0, -1) : value;
}

/**
 * Decoded path segments, or null when the path must not be served. A trailing slash yields
 * a final empty segment ("/a/" -> ["a", ""]); "/" yields [""].
 */
export function safeSegments(path: string): string[] | null {
  if (!path.startsWith("/")) {
    return null;
  }
  const raw = path.slice(1).split("/");
  const segments: string[] = [];
  for (const [index, part] of raw.entries()) {
    if (part === "") {
      if (index !== raw.length - 1) {
        return null;
      }
      segments.push("");
      continue;
    }
    let decoded: string;
    try {
      decoded = decodeURIComponent(part);
    } catch {
      return null;
    }
    if (
      decoded.startsWith(".") ||
      decoded.includes("/") ||
      decoded.includes("\\") ||
      decoded.includes("%") ||
      // eslint-disable-next-line no-control-regex
      /[\u0000-\u001f\u007f]/.test(decoded)
    ) {
      return null;
    }
    segments.push(decoded);
  }
  return segments;
}

/**
 * True for build output whose name carries a content hash, below an `assets` or `scenes`
 * directory. Two forms are recognised: the bundler's (`assets/index-B3xK9aZq.js`: the stem
 * ends in `-` or `.` plus eight characters of the base64url alphabet) and the site builder's
 * (`scenes/pool-0f3a9c21d4.jpg`: the stem ends in `-` or `.` plus eight or more hex digits).
 * Either way the hash must hold a digit or a capital letter, so ordinary words such as
 * `assets/tour-fallback.css` do not qualify.
 */
export function isHashedAsset(segments: readonly string[]): boolean {
  const name = segments.at(-1) ?? "";
  const directories = segments.slice(0, -1);
  if (!directories.includes("assets") && !directories.includes("scenes")) {
    return false;
  }
  const dot = name.lastIndexOf(".");
  if (dot <= 0) {
    return false;
  }
  const stem = name.slice(0, dot);
  const bundler = /[-.]([A-Za-z0-9_-]{8})$/.exec(stem)?.[1];
  const builder = /[-.]([0-9a-f]{8,})$/.exec(stem)?.[1];
  return [bundler, builder].some((hash) => hash !== undefined && /[0-9A-Z]/.test(hash));
}

function cachePolicy(segments: readonly string[]): CachePolicy {
  const name = segments.at(-1) ?? "";
  if (name === "index.html" || name === "tour.json") {
    return "short";
  }
  return isHashedAsset(segments) ? "immutable" : "default";
}

function encodePath(segments: readonly string[]): string {
  return "/" + segments.map((segment) => encodeURIComponent(segment)).join("/");
}

/** Replace the empty segment of a directory request with index.html. */
function withIndex(segments: readonly string[]): string[] {
  const out = [...segments];
  if (out.at(-1) === "") {
    out[out.length - 1] = "index.html";
  }
  return out;
}

function notFound(
  reason: NotFoundReason,
  previews: boolean,
  probePath: string | null = null,
): Decision {
  return { kind: "not_found", reason, previews, probePath };
}

export function route(host: string, path: string, config: RoutingConfig): Decision {
  const hostname = normalizeHost(host);
  const baseDomain = normalizeHost(config.baseDomain);
  const previewsHost = normalizeHost(config.previewsHost);
  if (baseDomain === "") {
    return notFound("unknown-host", false);
  }

  if (previewsHost !== "" && hostname === previewsHost) {
    const segments = safeSegments(path);
    if (segments === null) {
      return notFound("invalid-path", true);
    }
    const token = segments[0] ?? "";
    if (token === "") {
      return notFound("previews-root", true);
    }
    if (!isPreviewToken(token)) {
      return notFound("invalid-token", true);
    }
    if (segments.length === 1) {
      // Relative URLs inside the page only resolve below the token with the slash present.
      return { kind: "redirect", scope: "preview", location: `/${token}/` };
    }
    const rest = withIndex(segments.slice(1));
    return {
      kind: "asset",
      scope: "preview",
      key: token,
      assetPath: encodePath(["_p", token, ...rest]),
      probePath: encodePath(["_p", token, "index.html"]),
      cache: cachePolicy(rest),
    };
  }

  const suffix = `.${baseDomain}`;
  if (!hostname.endsWith(suffix)) {
    return notFound("unknown-host", false);
  }
  const slug = hostname.slice(0, -suffix.length);
  if (!isSlug(slug)) {
    return notFound("invalid-slug", false);
  }
  const probePath = encodePath([slug, "index.html"]);
  const segments = safeSegments(path);
  if (segments === null) {
    return notFound("invalid-path", false, probePath);
  }
  const rest = withIndex(segments);
  return {
    kind: "asset",
    scope: "tour",
    key: slug,
    assetPath: encodePath([slug, ...rest]),
    probePath,
    cache: cachePolicy(rest),
  };
}
