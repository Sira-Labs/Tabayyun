# Spec 045 — Mobile layouts, installable app, offline shell

Sprint 12, story S12-6 (the sprint's last). Depends on: spec 014 (the app's layout and
header), spec 041 (the link page outside the layout), ADR-0005 (one origin, Caddy at the
edge), ADR-0024 (the worker caches the shell only; written with this spec). Packages:
`web/` (layout, pages, `src/pwa/`, the service worker, `vite.config.ts`, `public/`),
`deploy/caddy/Caddyfile`, `api/tests/test_edge_headers.py`, `docs/`.

## Goal

Tabayyun is usable on a phone and can be installed. At phone width the navigation is a
bottom bar and a menu instead of a wrapping row of twelve links, no page scrolls sideways,
and controls are large enough to tap. The app has a complete manifest, offers "Install app"
where the browser allows it, opens without a connection to a shell that says it is offline,
and tells the user when a new version is ready.

## User story

As an operator on site (persona in `01-product-vision.md`) I open Tabayyun from my phone's
home screen and look at the open findings of my plant, so that I do not need a laptop to see
whether last night's data can be trusted.

## Interface

### Layout (below Tailwind's `md`, 768 px)

- Header: brand, workspace switcher, a `Menu` button (`aria-expanded`, `aria-controls`). The
  row of links is hidden; the menu lists every destination of the desktop navigation,
  the account link and sign-out, and "Install app" when available.
- Bottom bar (`nav aria-label="Primary"`): Overview, Findings, Series, Runs, and More (opens
  the menu). Fixed to the bottom with `env(safe-area-inset-bottom)`; the page's content ends
  above it. The current destination is marked with `aria-current="page"`.
- From `md` up nothing changes.
- The link page (`/share/…`) has neither bar nor menu.

### Manifest (`web/public/manifest.webmanifest`)

Adds `id: "/"`, `scope: "/"`, `lang: "en"`, `categories`, a maskable icon (512 px, safe
zone respected) beside the existing ones, and `shortcuts` to Findings and New run.
`index.html` gets `theme-color` (light and dark) and the Apple web-app metas.

### Service worker (`/sw.js`, built from `web/src/sw.ts`)

| Request | Answer |
|---|---|
| `/api/*`, `/healthz`, other origins, non-GET | not intercepted |
| navigation | network; on failure the cached `/index.html` |
| a precached asset (built scripts and styles, icons, manifest) | cache, then network |
| anything else | network |

The precache list and a build id are injected at build time. `install` fills a cache named
with the build id; `activate` deletes other Tabayyun caches and claims clients; a message
`{type: "skip-waiting"}` makes a waiting worker take over. Registered only in production
builds, after `load`.

### In the page (`web/src/pwa/`)

- `Offline` notice (`role="status"`): "You are offline. Tabayyun shows data only with a
  connection." shown while `navigator.onLine` is false, above the page's content, also on
  the sign-in page.
- `Update` notice: "A new version of Tabayyun is ready." with `Reload`; sends
  `skip-waiting` and reloads once the new worker controls the page.
- `Install app`: a button in the menu and on the account page while a
  `beforeinstallprompt` event is held; after `appinstalled`, or in standalone display, it is
  gone. Where there is no such event (Safari), the account page says how to add the app to
  the home screen.

### Edge

`/sw.js` and `/manifest.webmanifest` are served with `Cache-Control: no-cache`; the CSP is
unchanged (`default-src 'self'` covers the worker and the manifest).

## Behaviour

1. At 390 px wide: overview, findings, series list, series detail, runs, new run, compare,
   sources, suites, alerts, shared, account and admin do not scroll sideways; wide tables
   scroll inside their own region, which is focusable and named.
2. Buttons and links of the navigation, the bottom bar and the menu are at least 44 px high.
3. The menu closes on Escape, on a choice and on navigation; focus returns to the `Menu`
   button; while open, focus stays inside it.
4. The worker never answers an API request, also not with an error of its own: offline, the
   app's requests fail as fetches do, and pages show their existing error states under the
   offline notice.
5. A navigation to any route while offline renders the shell (the router then shows the
   route's error or sign-in state). A `/share/…` navigation offline renders the shell too;
   nothing is stored under its URL.
6. After a deploy the old shell keeps running until `Reload`; a tab opened fresh gets the
   new one once the worker has activated.
7. Without service-worker support, or in development, the app works as before and shows no
   install or update controls.

## Acceptance criteria

- [ ] Phone layout: bottom bar, menu with every destination, no wrapped link row; desktop
      unchanged (tests and screenshots at 390 px and 1280 px, light and dark).
- [ ] No sideways scroll at 390 px on the pages of Behaviour 1 (checked in Chromium by the
      script, `document.documentElement.scrollWidth ≤ innerWidth`, with seeded data).
- [ ] Menu and bar meet Behaviour 2 and 3 (tests: Escape, focus return, `aria-current`).
- [ ] The worker's routing is unit-tested: API and health never intercepted, navigation
      falls back to the shell, assets from the cache, a `/share/` URL never a cache key.
- [ ] `pnpm build` emits `sw.js` with the built assets in its precache list; a second build
      with a changed asset gives another build id.
- [ ] Offline notice, update notice and install button behave as specified (tests with
      mocked `navigator.onLine`, a fake registration and a fake `beforeinstallprompt`).
- [ ] In Chromium against the production build: `Page.getInstallabilityErrors` is empty, the
      worker controls the page, an offline reload renders the shell with the offline notice
      and makes no cached API answer (script `web/scripts/pwa-check.mjs`, output recorded
      below).
- [ ] The edge serves `/sw.js` and the manifest with `no-cache` (edge-header test; checked on
      staging after the merge).
- [ ] Screenshots in `docs/assets/screenshots/` (`mobile-*.png`).

## Test cases

Web (`web/src/__tests__/`): `layout.mobile.test.tsx` (bar, menu, destinations, focus,
Escape, share page without bar), `pwa.sw.test.ts` (routing as a pure function),
`pwa.notices.test.tsx` (offline, update, install). API: `test_edge_headers.py` for the two
paths. Script: `web/scripts/pwa-check.mjs` (Playwright against `vite preview`; not in CI,
which has no browser).

## Out of scope

- Data offline (ADR-0024). Push notifications. Background sync.
- A native app shell, app-store packaging.
- Redesigning tables as cards for phones: tables scroll in their region.
