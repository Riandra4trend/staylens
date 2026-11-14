import { describe, expect, it } from "vitest";

import { assetHeaders, contentSecurityPolicy } from "../src/policy";
import { previewServed } from "../src/previews";
import { isHashedAsset, route, type Decision } from "../src/routing";

const config = { baseDomain: "example.com", previewsHost: "view.example.com" };
const TOKEN = "Ab3_dE-9xYz0";

function asset(host: string, path: string): Extract<Decision, { kind: "asset" }> {
  const decision = route(host, path, config);
  if (decision.kind !== "asset") {
    throw new Error(`expected an asset for ${host}${path}, got ${JSON.stringify(decision)}`);
  }
  return decision;
}

function refused(host: string, path: string): Extract<Decision, { kind: "not_found" }> {
  const decision = route(host, path, config);
  if (decision.kind !== "not_found") {
    throw new Error(`expected not_found for ${host}${path}, got ${JSON.stringify(decision)}`);
  }
  return decision;
}

describe("tour hosts", () => {
  it("maps the host's slug to its directory", () => {
    const decision = asset("demo-villa.example.com", "/media/scenes/pool.jpg");
    expect(decision.scope).toBe("tour");
    expect(decision.key).toBe("demo-villa");
    expect(decision.assetPath).toBe("/demo-villa/media/scenes/pool.jpg");
    expect(decision.probePath).toBe("/demo-villa/index.html");
  });

  it("serves index.html for paths ending in a slash", () => {
    expect(asset("demo-villa.example.com", "/").assetPath).toBe("/demo-villa/index.html");
    expect(asset("demo-villa.example.com", "/embed/").assetPath).toBe(
      "/demo-villa/embed/index.html",
    );
  });

  it("does not guess an index for a path without the slash", () => {
    expect(asset("demo-villa.example.com", "/embed").assetPath).toBe("/demo-villa/embed");
  });

  it("ignores case, port and a trailing dot in the host", () => {
    expect(asset("Demo-Villa.EXAMPLE.com", "/").assetPath).toBe("/demo-villa/index.html");
    expect(asset("demo-villa.example.com:8787", "/").key).toBe("demo-villa");
    expect(asset("demo-villa.example.com.", "/").key).toBe("demo-villa");
  });

  it("keeps the case of the path and re-encodes it", () => {
    expect(asset("demo-villa.example.com", "/media/Pool%20View.JPG").assetPath).toBe(
      "/demo-villa/media/Pool%20View.JPG",
    );
  });
});

describe("previews host", () => {
  it("maps /<token>/... below /_p/<token>", () => {
    const decision = asset("view.example.com", `/${TOKEN}/film-16x9.mp4`);
    expect(decision.scope).toBe("preview");
    expect(decision.key).toBe(TOKEN);
    expect(decision.assetPath).toBe(`/_p/${TOKEN}/film-16x9.mp4`);
    expect(decision.probePath).toBe(`/_p/${TOKEN}/index.html`);
  });

  it("serves the page and the embedded tour as directory indexes", () => {
    expect(asset("VIEW.example.com", `/${TOKEN}/`).assetPath).toBe(`/_p/${TOKEN}/index.html`);
    expect(asset("view.example.com", `/${TOKEN}/tour/`).assetPath).toBe(
      `/_p/${TOKEN}/tour/index.html`,
    );
  });

  it("redirects a bare token to the directory so relative URLs resolve", () => {
    expect(route("view.example.com", `/${TOKEN}`, config)).toEqual({
      kind: "redirect",
      scope: "preview",
      location: `/${TOKEN}/`,
    });
  });

  it("has nothing at its root and is never passed through", () => {
    const decision = refused("view.example.com", "/");
    expect(decision.reason).toBe("previews-root");
    expect(decision.previews).toBe(true);
  });

  it.each(["/short/", "/has.dot.token/", `/${"a".repeat(65)}/`, "/caf%C3%A9-token/"])(
    "refuses the malformed token in %s",
    (path) => {
      expect(refused("view.example.com", path).reason).toBe("invalid-token");
    },
  );

  it("is not treated as the tour 'view'", () => {
    expect(asset("view.example.com", `/${TOKEN}/tour.json`).assetPath).toBe(
      `/_p/${TOKEN}/tour.json`,
    );
  });
});

describe("hosts that are not tours", () => {
  it.each(["example.com", "other.org", "example.com.evil.org", "notexample.com", ""])(
    "treats %j as unknown",
    (host) => {
      const decision = refused(host, "/");
      expect(decision.reason).toBe("unknown-host");
      expect(decision.previews).toBe(false);
      expect(decision.probePath).toBeNull();
    },
  );

  it.each([
    "_p.example.com",
    "_assets.example.com",
    "a_b.example.com",
    "ab.example.com",
    `${"a".repeat(41)}.example.com`,
    "-villa.example.com",
    "villa-.example.com",
    "vil--la.example.com",
    "deep.demo-villa.example.com",
    "xn--caf-dma.example.com.",
    ".example.com",
  ])("does not accept %j as a slug", (host) => {
    const decision = refused(host, "/");
    expect(decision.reason).toBe("invalid-slug");
    expect(decision.probePath).toBeNull();
  });

  it("accepts slugs at the length limits", () => {
    expect(asset("abc.example.com", "/").key).toBe("abc");
    expect(asset(`${"a".repeat(40)}.example.com`, "/").key).toBe("a".repeat(40));
  });

  it("routes nothing while no base domain is configured", () => {
    const decision = route("demo-villa.example.com", "/", { baseDomain: "", previewsHost: "" });
    expect(decision.kind).toBe("not_found");
  });
});

describe("paths that try to leave the directory", () => {
  it.each([
    "/../other-villa/tour.json",
    "/media/../../other-villa/tour.json",
    "/./tour.json",
    "/%2e%2e/other-villa/tour.json",
    "/%2E%2E%2Fother-villa/tour.json",
    "/..%2fother-villa/tour.json",
    "/media%2f..%2f..%2fother-villa/tour.json",
    "/%252e%252e/other-villa/tour.json",
    "/..\\other-villa\\tour.json",
    "/%5c..%5cother-villa/tour.json",
    "/media//tour.json",
    "//other-villa/tour.json",
    "/.git/config",
    "/media/.hidden.jpg",
    "/media/%00.jpg",
    "/media/%0d%0aSet-Cookie.jpg",
    "/%E0%A4%A",
    "media/pool.jpg",
  ])("refuses %j on a tour host and still names the tour", (path) => {
    const decision = refused("demo-villa.example.com", path);
    expect(decision.reason).toBe("invalid-path");
    expect(decision.probePath).toBe("/demo-villa/index.html");
  });

  it.each([`/${TOKEN}/../${TOKEN}x/index.html`, `/${TOKEN}/%2e%2e/x`, `/${TOKEN}/..%5cx`, "/../demo-villa/"])(
    "refuses %j on the previews host",
    (path) => {
      const decision = refused("view.example.com", path);
      expect(decision.reason).toBe("invalid-path");
      expect(decision.previews).toBe(true);
    },
  );

  it("cannot reach previews or another tour through any accepted tour path", () => {
    for (const path of ["/_p/x/index.html", "/other-villa/tour.json", "/_p%2f/x"]) {
      const decision = route("demo-villa.example.com", path, config);
      if (decision.kind === "asset") {
        expect(decision.assetPath.startsWith("/demo-villa/")).toBe(true);
      }
    }
  });
});

describe("cache policy", () => {
  it("revalidates index.html and tour.json quickly", () => {
    expect(asset("demo-villa.example.com", "/").cache).toBe("short");
    expect(asset("demo-villa.example.com", "/tour.json").cache).toBe("short");
    expect(asset("view.example.com", `/${TOKEN}/tour/tour.json`).cache).toBe("short");
  });

  it("marks content-hashed viewer assets immutable", () => {
    expect(asset("demo-villa.example.com", "/assets/index-B3xK9aZq.js").cache).toBe("immutable");
    expect(asset("view.example.com", `/${TOKEN}/tour/assets/viewer.Dk2_x-7Q.css`).cache).toBe(
      "immutable",
    );
    expect(asset("demo-villa.example.com", "/scenes/pool-0f3a9c21d4.jpg").cache).toBe("immutable");
  });

  it("gives everything else the default", () => {
    expect(asset("demo-villa.example.com", "/scenes/pool.jpg").cache).toBe("default");
    expect(asset("demo-villa.example.com", "/robots.txt").cache).toBe("default");
    expect(asset("view.example.com", `/${TOKEN}/film-9x16.mp4`).cache).toBe("default");
  });

  it.each([
    [["assets", "index-B3xK9aZq.js"], true],
    [["tour", "assets", "chunk.a1b2c3d4.js"], true],
    [["assets", "tour-fallback.css"], false],
    [["assets", "viewer.js"], false],
    [["assets", "B3xK9aZq.js"], false],
    [["scenes", "pool-0f3a9c21d4.jpg"], true],
    [["tour", "scenes", "pool-thumb-0f3a9c21d4.jpg"], true],
    [["scenes", "logo-0f3a9c21d4.svg"], true],
    [["scenes", "pool.jpg"], false],
    [["scenes", "pool-deadbeef.jpg"], false],
    [["scenes", "pool-0f3a.jpg"], false],
    [["media", "index-B3xK9aZq.js"], false],
    [["index-B3xK9aZq.js"], false],
    [["assets", "index-B3xK9aZq"], false],
  ] as const)("isHashedAsset(%j) is %j", (segments, expected) => {
    expect(isHashedAsset(segments)).toBe(expected);
  });
});

describe("response headers", () => {
  it("keeps every source on the site's own origin", () => {
    for (const scope of ["tour", "preview"] as const) {
      const csp = contentSecurityPolicy(scope);
      expect(csp).not.toMatch(/https?:|\*/);
      expect(csp).toContain("default-src 'self'");
      expect(csp).toContain("object-src 'none'");
    }
  });

  it("lets the viewer and the preview page run", () => {
    const directives = new Map(
      contentSecurityPolicy("preview")
        .split("; ")
        .map((directive) => {
          const [name, ...values] = directive.split(" ");
          return [name, values] as const;
        }),
    );
    expect(directives.get("style-src")).toEqual(["'self'", "'unsafe-inline'"]);
    expect(directives.get("img-src")).toEqual(["'self'", "data:", "blob:"]);
    expect(directives.get("media-src")).toContain("'self'");
    expect(directives.get("frame-src")).toEqual(["'self'"]);
    expect(directives.get("frame-ancestors")).toEqual(["'self'"]);
    expect(directives.get("script-src")).not.toContain("'unsafe-inline'");
  });

  it("allows a preview to be framed by its own page only", () => {
    const headers = assetHeaders("preview", "short");
    expect(headers["X-Frame-Options"]).toBe("SAMEORIGIN");
    expect(headers["X-Robots-Tag"]).toBe("noindex");
  });

  it("leaves purchased tours indexable and embeddable in the owner's website", () => {
    const headers = assetHeaders("tour", "default");
    expect(headers["X-Robots-Tag"]).toBeUndefined();
    expect(headers["X-Frame-Options"]).toBeUndefined();
    expect(headers["Content-Security-Policy"]).not.toContain("frame-ancestors");
    expect(headers["X-Content-Type-Options"]).toBe("nosniff");
    expect(headers["Referrer-Policy"]).toBe("strict-origin-when-cross-origin");
  });

  it("maps cache policies to Cache-Control and forbids rewriting by the edge", () => {
    expect(assetHeaders("tour", "immutable")["Cache-Control"]).toBe(
      "public, max-age=31536000, immutable, no-transform",
    );
    expect(assetHeaders("tour", "short")["Cache-Control"]).toBe(
      "public, max-age=60, must-revalidate, no-transform",
    );
    expect(assetHeaders("preview", "default")["Cache-Control"]).toBe(
      "public, max-age=3600, no-transform",
    );
  });
});

describe("preview lifetime", () => {
  const END = 1_800_000_000;
  const list = { [TOKEN]: END };

  it("serves a listed preview until the second it ends", () => {
    expect(previewServed(list, TOKEN, (END - 86_400) * 1000)).toBe(true);
    expect(previewServed(list, TOKEN, END * 1000 - 1)).toBe(true);
    expect(previewServed(list, TOKEN, END * 1000)).toBe(false);
    expect(previewServed(list, TOKEN, (END + 86_400) * 1000)).toBe(false);
  });

  it("serves nothing the list does not name, inherited property names included", () => {
    for (const token of ["Unlisted_Tok3n", "constructor", "__proto__", "hasOwnProperty"]) {
      expect(previewServed(list, token, 0)).toBe(false);
    }
  });
});
