import { createReadStream, existsSync, statSync } from 'node:fs';
import { extname, resolve, sep } from 'node:path';

import type { Plugin } from 'vite';
import { defineConfig } from 'vitest/config';

const CONTENT_TYPES: Record<string, string> = {
  '.json': 'application/json',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.png': 'image/png',
  '.webp': 'image/webp',
  '.svg': 'image/svg+xml',
};

/**
 * `npm run dev` needs a tour to show. Point STAYLENS_TOUR_DIR at a site made by the Python
 * builder and the dev server answers ./tour.json and ./scenes/* from it. Nothing is copied
 * into the viewer, so a tour can never end up inside the build that every tour shares.
 */
function serveTour(directory: string | undefined): Plugin {
  return {
    name: 'staylens-serve-tour',
    apply: 'serve',
    configureServer(server) {
      if (directory === undefined || directory === '') {
        return;
      }
      const root = resolve(directory);
      server.middlewares.use((request, response, next) => {
        const path = decodeURIComponent((request.url ?? '').split('?')[0] ?? '');
        if (path !== '/tour.json' && !path.startsWith('/scenes/')) {
          next();
          return;
        }
        const file = resolve(root, `.${path}`);
        if (!file.startsWith(root + sep) || !existsSync(file) || !statSync(file).isFile()) {
          next();
          return;
        }
        response.setHeader(
          'Content-Type',
          CONTENT_TYPES[extname(file).toLowerCase()] ?? 'application/octet-stream',
        );
        createReadStream(file).pipe(response);
      });
    },
  };
}

// `base: './'` keeps every URL in the built site relative, so one build works at
// https://<slug>.<domain>/ and under https://<previews-host>/<token>/ alike.
export default defineConfig({
  base: './',
  plugins: [serveTour(process.env['STAYLENS_TOUR_DIR'])],
  build: {
    target: 'es2022',
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    // three.js and Photo Sphere Viewer ship as one chunk; the default 500 kB warning is noise.
    chunkSizeWarningLimit: 1200,
  },
  test: {
    include: ['tests/**/*.test.ts'],
    environment: 'node',
  },
});
