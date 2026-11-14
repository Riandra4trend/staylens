import { afterEach, describe, expect, it, vi } from "vitest";

import worker, { type Env } from "../src/index";

const { TOKEN, ENDED, UNLISTED } = vi.hoisted(() => ({
  TOKEN: "Ab3_dE-9xYz0",
  ENDED: "Ended_Tok3n-1",
  UNLISTED: "Unlisted_Tok3n",
}));

// Stands in for the list generated at deploy: one preview that lives until 2100 and one
// that ended in 2023.
vi.mock("../src/previews.json", () => ({
  default: { [TOKEN]: 4102444800, [ENDED]: 1700000000 },
}));

const FILM = Uint8Array.from({ length: 1000 }, (_, index) => index % 251);

/** An assets binding over an in-memory file table; records the requests it receives. */
function assets(files: Record<string, { body: Uint8Array | string; type: string }>) {
  const requests: Request[] = [];
  const binding = {
    async fetch(input: Request): Promise<Response> {
      requests.push(input);
      const file = files[new URL(input.url).pathname];
      if (file === undefined) {
        return new Response(null, { status: 404 });
      }
      const headers = { "Content-Type": file.type, ETag: '"v1"' };
      if (input.headers.get("if-none-match") === '"v1"') {
        return new Response(null, { status: 304, headers });
      }
      return new Response(input.method === "HEAD" ? null : file.body, { status: 200, headers });
    },
  };
  return { binding: binding as unknown as Fetcher, requests };
}

const FILES = {
  "/demo-villa/index.html": { body: "<h1>tour</h1>", type: "text/html; charset=utf-8" },
  "/demo-villa/tour.json": { body: '{"id":"t-1"}', type: "application/json" },
  "/demo-villa/assets/index-B3xK9aZq.js": { body: "viewer()", type: "text/javascript" },
  [`/_p/${TOKEN}/index.html`]: { body: "<h1>preview</h1>", type: "text/html; charset=utf-8" },
  [`/_p/${TOKEN}/film-16x9.mp4`]: { body: FILM, type: "video/mp4" },
  [`/_p/${ENDED}/index.html`]: { body: "<h1>ended</h1>", type: "text/html; charset=utf-8" },
  [`/_p/${ENDED}/film-16x9.mp4`]: { body: FILM, type: "video/mp4" },
  [`/_p/${UNLISTED}/index.html`]: { body: "<h1>stray</h1>", type: "text/html; charset=utf-8" },
};

function setup(passthrough = false) {
  const { binding, requests } = assets(FILES);
  const env: Env = {
    ASSETS: binding,
    BASE_DOMAIN: "example.com",
    PREVIEWS_HOST: "view.example.com",
    PASSTHROUGH: passthrough ? "true" : "false",
  };
  const call = (url: string, init?: RequestInit) => worker.fetch(new Request(url, init), env);
  return { call, requests };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("serving", () => {
  it("serves a tour by host with the binding's content type and the tour policy", async () => {
    const { call } = setup();
    const response = await call("https://demo-villa.example.com/");

    expect(response.status).toBe(200);
    expect(await response.text()).toBe("<h1>tour</h1>");
    expect(response.headers.get("Content-Type")).toBe("text/html; charset=utf-8");
    expect(response.headers.get("Cache-Control")).toBe(
      "public, max-age=60, must-revalidate, no-transform",
    );
    expect(response.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(response.headers.get("X-Robots-Tag")).toBeNull();
    expect(response.headers.get("X-Frame-Options")).toBeNull();
  });

  it("caches hashed viewer assets for a year", async () => {
    const { call } = setup();
    const response = await call("https://demo-villa.example.com/assets/index-B3xK9aZq.js");

    expect(response.headers.get("Cache-Control")).toBe(
      "public, max-age=31536000, immutable, no-transform",
    );
  });

  it("serves a preview noindex and frameable by its own origin only", async () => {
    const { call } = setup();
    const response = await call(`https://view.example.com/${TOKEN}/`);

    expect(response.status).toBe(200);
    expect(await response.text()).toBe("<h1>preview</h1>");
    expect(response.headers.get("X-Robots-Tag")).toBe("noindex");
    expect(response.headers.get("X-Frame-Options")).toBe("SAMEORIGIN");
    expect(response.headers.get("Content-Security-Policy")).toContain("frame-ancestors 'self'");
    expect(response.headers.get("Content-Security-Policy")).toContain("frame-src 'self'");
  });

  it("stops serving a preview once it has ended, without reading its files", async () => {
    const { call, requests } = setup();

    for (const path of ["/", "/film-16x9.mp4"]) {
      const response = await call(`https://view.example.com/${ENDED}${path}`);
      expect(response.status).toBe(404);
      expect(response.headers.get("Cache-Control")).toBe("no-store");
    }
    expect(requests).toHaveLength(0);
  });

  it("does not serve a preview directory the list does not name", async () => {
    const { call, requests } = setup();
    const response = await call(`https://view.example.com/${UNLISTED}/`);

    expect(response.status).toBe(404);
    expect(requests).toHaveLength(0);
  });

  it("passes revalidation through and keeps 304 answers", async () => {
    const { call } = setup();
    const response = await call("https://demo-villa.example.com/tour.json", {
      headers: { "If-None-Match": '"v1"' },
    });

    expect(response.status).toBe(304);
    expect(response.headers.get("ETag")).toBe('"v1"');
    expect(response.headers.get("Cache-Control")).toBe(
      "public, max-age=60, must-revalidate, no-transform",
    );
  });

  it("answers HEAD without a body", async () => {
    const { call } = setup();
    const response = await call("https://demo-villa.example.com/tour.json", { method: "HEAD" });

    expect(response.status).toBe(200);
    expect(await response.text()).toBe("");
  });

  it("redirects a bare preview token to its directory, keeping the query", async () => {
    const { call } = setup();
    const response = await call(`https://view.example.com/${TOKEN}?utm=mail`);

    expect(response.status).toBe(308);
    expect(response.headers.get("Location")).toBe(`/${TOKEN}/?utm=mail`);
  });
});

describe("byte ranges", () => {
  const film = `https://view.example.com/${TOKEN}/film-16x9.mp4`;

  it("advertises range support on complete responses", async () => {
    const { call } = setup();
    const response = await call(film);

    expect(response.status).toBe(200);
    expect(response.headers.get("Accept-Ranges")).toBe("bytes");
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(FILM);
  });

  it.each([
    ["bytes=0-99", 0, 99],
    ["bytes=250-260", 250, 260],
    ["bytes=990-", 990, 999],
    ["bytes=-10", 990, 999],
    ["bytes=995-5000", 995, 999],
  ])("answers %s with exactly that part of the file", async (header, start, end) => {
    const { call } = setup();
    const response = await call(film, { headers: { Range: header } });

    expect(response.status).toBe(206);
    expect(response.headers.get("Content-Range")).toBe(`bytes ${start}-${end}/1000`);
    expect(response.headers.get("Content-Type")).toBe("video/mp4");
    expect(response.headers.get("X-Robots-Tag")).toBe("noindex");
    expect(new Uint8Array(await response.arrayBuffer())).toEqual(FILM.slice(start, end + 1));
  });

  it("answers a range beyond the file with 416 and the file size", async () => {
    const { call } = setup();
    const response = await call(film, { headers: { Range: "bytes=1000-" } });

    expect(response.status).toBe(416);
    expect(response.headers.get("Content-Range")).toBe("bytes */1000");
    expect(await response.text()).toBe("");
  });

  it("honours If-Range: a current validator gets the part, a stale one the whole file", async () => {
    const { call } = setup();
    const current = await call(film, { headers: { Range: "bytes=0-9", "If-Range": '"v1"' } });
    const stale = await call(film, { headers: { Range: "bytes=0-9", "If-Range": '"v0"' } });

    expect(current.status).toBe(206);
    expect(stale.status).toBe(200);
    expect((await stale.arrayBuffer()).byteLength).toBe(1000);
  });

  it.each(["bytes=0-9,20-29", "items=0-9", "bytes=9-0"])(
    "serves the whole file for the unsupported range %j",
    async (header) => {
      const { call } = setup();
      const response = await call(film, { headers: { Range: header } });

      expect(response.status).toBe(200);
      expect((await response.arrayBuffer()).byteLength).toBe(1000);
    },
  );
});

describe("refusals", () => {
  it.each([
    "https://other-villa.example.com/",
    "https://demo-villa.example.com/missing.js",
    "https://example.com/",
    "https://evil.org/",
    "https://view.example.com/",
    "https://view.example.com/Zz9_unknown-1/",
    `https://demo-villa.example.com/_p/${TOKEN}/index.html`,
    `https://_p.example.com/${TOKEN}/index.html`,
    `https://demo-villa.example.com/%2e%2e/_p/${TOKEN}/index.html`,
    `https://demo-villa.example.com/..%5c_p%5c${TOKEN}%5cindex.html`,
  ])("answers %s with the 404 page", async (url) => {
    const { call } = setup();
    const response = await call(url);

    expect(response.status).toBe(404);
    expect(response.headers.get("Cache-Control")).toBe("no-store");
    expect(response.headers.get("X-Robots-Tag")).toBe("noindex");
    expect(await response.text()).toContain("Nothing here");
  });

  it.each(["POST", "PUT", "DELETE", "PATCH", "OPTIONS"])(
    "refuses %s with 405 and never reads the asset",
    async (method) => {
      const { call, requests } = setup();
      const response = await call("https://demo-villa.example.com/tour.json", { method });

      expect(response.status).toBe(405);
      expect(response.headers.get("Allow")).toBe("GET, HEAD");
      expect(requests).toEqual([]);
    },
  );

  it("only ever asks the binding for GET or HEAD", async () => {
    const { call, requests } = setup(true);
    vi.stubGlobal("fetch", async () => new Response("origin"));
    await call("https://demo-villa.example.com/tour.json", { method: "POST", body: "x" });

    expect(requests.map((request) => request.method)).toEqual(["HEAD"]);
  });
});

describe("passthrough", () => {
  function origin() {
    const seen: Request[] = [];
    vi.stubGlobal("fetch", async (request: Request) => {
      seen.push(request);
      return new Response("from the origin", { status: 200 });
    });
    return seen;
  }

  it.each(["https://shop.example.com/cart", "https://other-villa.example.com/", "https://my_app.example.com/"])(
    "hands %s to the origin when it is not a tour",
    async (url) => {
      const seen = origin();
      const { call } = setup(true);
      const response = await call(url, { method: "POST", body: "payload" });

      expect(await response.text()).toBe("from the origin");
      expect(seen.map((request) => [request.method, request.url])).toEqual([["POST", url]]);
    },
  );

  it("keeps a published tour's own 404s and 405s", async () => {
    const seen = origin();
    const { call } = setup(true);

    expect((await call("https://demo-villa.example.com/missing.js")).status).toBe(404);
    expect((await call("https://demo-villa.example.com/", { method: "POST" })).status).toBe(405);
    expect((await call("https://demo-villa.example.com/%2e%2e/x")).status).toBe(404);
    expect((await call("https://demo-villa.example.com/")).status).toBe(200);
    expect(seen).toEqual([]);
  });

  it("never passes the previews host through", async () => {
    const seen = origin();
    const { call } = setup(true);

    expect((await call("https://view.example.com/")).status).toBe(404);
    expect((await call("https://view.example.com/Zz9_unknown-1/")).status).toBe(404);
    expect((await call(`https://view.example.com/${TOKEN}/`)).status).toBe(200);
    expect(seen).toEqual([]);
  });

  it("is off unless PASSTHROUGH is \"true\"", async () => {
    const seen = origin();
    const { call } = setup(false);

    expect((await call("https://shop.example.com/cart")).status).toBe(404);
    expect(seen).toEqual([]);
  });
});
