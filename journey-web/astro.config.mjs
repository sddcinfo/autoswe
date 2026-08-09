import { defineConfig } from 'astro/config';
import tailwindcss from '@tailwindcss/vite';

// Static build: output goes to dist/ and is served by the journey server.
//
// `base` is configurable so a snapshot can be rebuilt self-contained under its
// own prefix (JOURNEY_BASE=/snapshots/<id>/); defaults to root for the live site.
export default defineConfig({
  output: 'static',
  // outDir + base are env-configurable so a snapshot can be built self-contained
  // under its own prefix (JOURNEY_BASE=/snapshots/<id>/ JOURNEY_OUTDIR=<dir>)
  // without clobbering the live dist/.
  outDir: process.env.JOURNEY_OUTDIR || './dist',
  base: process.env.JOURNEY_BASE || '/',
  site: process.env.JOURNEY_SITE || undefined,
  trailingSlash: 'ignore',
  build: {
    inlineStylesheets: 'auto',
    assets: 'assets',
  },
  // Tailwind v4 via its native Vite plugin. Astro 6's rolldown-based vite used
  // to trip this plugin ("Missing field `tsconfigPaths`"), which is why the
  // scaffold ran Tailwind through @tailwindcss/postcss instead; Astro 7's Vite 8
  // fixed that, and the PostCSS path broke the other way (bare `@import
  // "tailwindcss"` no longer resolves under Vite 8's CSS pipeline), so this is
  // now the only wired-up option (same as wiki-site).
  vite: { plugins: [tailwindcss()] },
});
