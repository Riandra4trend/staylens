/**
 * StayLens edge Worker: serves every purchased tour and every preview page from one static
 * assets binding, choosing the directory by Host header (see routing.ts).
 *
 * The Worker runs before the assets layer (`run_worker_first`), with `html_handling` and
 * `not_found_handling` off, so the only files reachable are the ones routing.ts names.
 *
 * PASSTHROUGH ("true" in wildcard mode on a shared domain): a request for a host that is not
 * a published tour is handed to the origin untouched, so other sub-domains of the zone keep
 * working behind the wildcard route. Whether a slug-shaped host is a published tour is
 * answered by its index.html in the assets. The previews host is never passed through.
 *
 * A preview is served only while previews.ts lists it with an end date in the future.
 */

import {
  ALLOWED_METHODS,
  FORWARDED_REQUEST_HEADERS,
  assetHeaders,
  errorHeaders,
} from "./policy";
import { PREVIEWS, previewServed } from "./previews";
import { parseRange } from "./range";
import { route } from "./routing";

export interface Env {
  ASSETS: Fetcher;
  BASE_DOMAIN: string;
  PREVIEWS_HOST: string;
  PASSTHROUGH: string;
}

const NOT_FOUND_PAGE = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Not found</title>
<style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1220;color:#e5e7eb;font:16px/1.5 system-ui,sans-serif}
main{text-align:center;padding:2rem}
h1{font-size:1.5rem;margin:0 0 .5rem}
p{margin:0;color:#9ca3af}
</style>
</head>
<body><main><h1>Nothing here</h1><p>This page does not exist or is no longer available.</p></main></body>
</html>
`;

function page(request: Request, status: number, extra: Record<string, string> = {}): Response {
  const body = request.method === "HEAD" ? null : NOT_FOUND_PAGE;
  return new Response(body, { status, headers: { ...errorHeaders(), ...extra } });
}

async function exists(env: Env, origin: string, path: string): Promise<boolean> {
  const response = await env.ASSETS.fetch(new Request(new URL(path, origin), { method: "HEAD" }));
  return response.status === 200;
}

/**
 * True when the request asks for a byte range this Worker can cut out of a complete asset
 * response: a GET whose If-Range (if any) still names the current entity, on a body that
 * is not content-encoded.
 */
function wantsRange(request: Request, asset: Response): boolean {
  if (request.method !== "GET" || !request.headers.has("range")) {
    return false;
  }
  const ifRange = request.headers.get("if-range");
  return (
    !asset.headers.has("content-encoding") &&
    (ifRange === null || ifRange === asset.headers.get("etag"))
  );
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const decision = route(url.hostname, url.pathname, {
      baseDomain: env.BASE_DOMAIN,
      previewsHost: env.PREVIEWS_HOST,
    });
    const passthrough = env.PASSTHROUGH === "true";
    const readOnly = request.method === "GET" || request.method === "HEAD";

    // True when the request may belong to another origin behind the wildcard route.
    const foreign = async (probePath: string | null, previews: boolean): Promise<boolean> => {
      if (!passthrough || previews) {
        return false;
      }
      return probePath === null || !(await exists(env, url.origin, probePath));
    };

    if (decision.kind === "not_found") {
      if (await foreign(decision.probePath, decision.previews)) {
        return fetch(request);
      }
      return readOnly ? page(request, 404) : page(request, 405, { Allow: ALLOWED_METHODS });
    }

    const previews = decision.scope === "preview";
    if (!readOnly) {
      if (decision.kind === "asset" && (await foreign(decision.probePath, previews))) {
        return fetch(request);
      }
      return page(request, 405, { Allow: ALLOWED_METHODS });
    }

    if (decision.kind === "redirect") {
      return new Response(null, {
        status: 308,
        headers: { ...errorHeaders(), Location: decision.location + url.search },
      });
    }
    if (previews && !previewServed(PREVIEWS, decision.key, Date.now())) {
      return page(request, 404);
    }

    const forwarded = new Headers();
    for (const name of FORWARDED_REQUEST_HEADERS) {
      const value = request.headers.get(name);
      if (value !== null) {
        forwarded.set(name, value);
      }
    }
    const asset = await env.ASSETS.fetch(
      new Request(new URL(decision.assetPath, url.origin), {
        method: request.method,
        headers: forwarded,
      }),
    );
    if (asset.status === 404) {
      if (await foreign(decision.probePath, previews)) {
        return fetch(request);
      }
      return page(request, 404);
    }

    // 200, 304 and whatever else the binding answers keep their status and entity headers
    // (Content-Type, ETag); only the policy headers are set.
    const headers = new Headers(asset.headers);
    for (const [name, value] of Object.entries(assetHeaders(decision.scope, decision.cache))) {
      headers.set(name, value);
    }
    if (asset.status !== 200) {
      return new Response(asset.body, { status: asset.status, headers });
    }
    headers.set("Accept-Ranges", "bytes");
    if (!wantsRange(request, asset)) {
      return new Response(asset.body, { status: 200, headers });
    }

    // The binding states no length, so the file (at most 25 MiB) is read to learn its size.
    const bytes = await asset.arrayBuffer();
    const range = parseRange(request.headers.get("range"), bytes.byteLength);
    if (range === null) {
      return new Response(bytes, { status: 200, headers });
    }
    if (range === "unsatisfiable") {
      headers.set("Content-Range", `bytes */${bytes.byteLength}`);
      return new Response(null, { status: 416, headers });
    }
    headers.set("Content-Range", `bytes ${range.start}-${range.end}/${bytes.byteLength}`);
    return new Response(bytes.slice(range.start, range.end + 1), { status: 206, headers });
  },
} satisfies ExportedHandler<Env>;
