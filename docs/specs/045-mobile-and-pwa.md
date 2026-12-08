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

- [x] Phone layout: bottom bar, menu with every destination, no wrapped link row; desktop
      unchanged (tests and screenshots at 390 px and 1280 px, light and dark).
- [x] No sideways scroll at 390 px on the pages of Behaviour 1 (checked in Chromium by the
      script, `document.documentElement.scrollWidth ≤ innerWidth`, with seeded data).
- [x] Menu and bar meet Behaviour 2 and 3 (tests: Escape, focus return, `aria-current`).
- [x] The worker's routing is unit-tested: API and health never intercepted, navigation
      falls back to the shell, assets from the cache, a `/share/` URL never a cache key.
- [x] `pnpm build` emits `sw.js` with the built assets in its precache list; a second build
      with a changed asset gives another build id.
- [x] Offline notice, update notice and install button behave as specified (tests with
      mocked `navigator.onLine`, a fake registration and a fake `beforeinstallprompt`).
- [x] In Chromium against the production build: `Page.getInstallabilityErrors` is empty, the
      worker controls the page, an offline reload renders the shell with the offline notice
      and makes no cached API answer (script `web/scripts/pwa-check.mjs`, output recorded
      below).
- [x] The edge serves `/sw.js` and the manifest with `no-cache` (edge-header test; checked on
      staging after the merge).
- [x] Screenshots in `docs/assets/screenshots/` (`mobile-*.png`).

## Test cases

Web (`web/src/__tests__/`): `layout.mobile.test.tsx` (bar, menu, destinations, focus,
Escape, share page without bar), `pwa.sw.test.ts` (routing as a pure function),
`pwa.notices.test.tsx` (offline, update, install). API: `test_edge_headers.py` for the two
paths. Script: `web/scripts/pwa-check.mjs` (Playwright against `vite preview`; not in CI,
which has no browser).

## Check in Chromium (8 Dec 2026)

`node web/scripts/pwa-check.mjs` against `pnpm build && pnpm preview`, proxied to a local API
in dev sign-in mode with the demo seed plus one suite and one alert rule made through the
API (the seed makes neither, and their detail pages are measured): every check passed.

- Manifest: served as `application/manifest+json` with `id`, `scope`, `start_url` `/`,
  `display` `standalone`, icons 192 and 512 (`any`) and 512 (`maskable`), two shortcuts;
  Chromium parses it without errors and `Page.getInstallabilityErrors` is empty.
- Worker: `/sw.js` controls the page after a reload; one cache named with the build id, 38
  entries (index.html and the built files), no API answer and no `/share/` URL in it.
- Online, 148 API responses and none from the worker. Offline, a reload renders the shell
  with the offline notice, 12 API requests fail and none is answered; an offline `/share/…`
  navigation renders the shell and the cache is unchanged.
- At 390 px, 23 pages (the pages of Behaviour 1, the admin tabs and three detail pages) have
  a scroll width of exactly 390; bar, `Menu` button and menu items are at least 44 px high;
  the bar is fixed and the content ends above it. A page is measured only once its heading
  and a piece of its content are visible, nothing is loading and it shows no error; a page
  that does not get there, or a list the pages need that is missing, fails the run (added
  after review; the check was seen failing before two expectations were corrected).
- Build id: the same for two builds of the same source, another with one CSS rule changed.

## Implementation notes

- **No page scrolled sideways before this spec**; the only change to pages is that the 17
  table scroll regions are named and focusable.
- **The script requires `scrollWidth` and `innerWidth` to equal 390**: with an emulated
  phone an overflowing page widens `innerWidth` too, so "≤" would always pass.
- **Phone or desktop is decided in script** (`matchMedia("(min-width: 48rem)")`), so only
  one navigation is in the document; without `matchMedia` it is the desktop.
- **Focus returns to the button that opened the menu**, `Menu` or the bar's `More`.
- **A loop was fixed that Behaviour 5 exposed:** offline, the layout went back and forth
  between "Checking your session…" and the page, with hundreds of failed requests for the
  session; "checking" is now the first check only. The loop existed for any failing session
  request.
- **Every built file is precached** (about 0.9 MB with the lazy route chunks), so any route
  renders offline; the worker itself and `version.json` are not.
- **The worker is a second Vite build** after the app's (one file, the asset list and a
  build id injected; the id is a SHA-256 over names and contents of the precached files).
- **The offline shell of a `/share/…` navigation is answered with `Referrer-Policy:
  no-referrer`**, as the edge answers online. Registration also asks for an update when the
  tab becomes visible again.
- **The notices also show on "No access"**, which shares its frame with the sign-in page.
- **The Safari hint shows wherever no install prompt is held** and the app is not running
  standalone, so also in a Chromium that already has the app installed.
- **The edge** has one new block for the two paths, in the form of the share page's block.
  It was not run through Caddy before the merge; the web image validates the Caddyfile when
  it is built, and the headers are checked on staging.
- **Not seen in a browser:** a real install prompt and standalone display, the update notice
  with two deployed versions (both covered with fakes in Vitest), Safari and iOS with their
  safe-area insets, dark mode beyond the findings page and the menu.

## Out of scope

- Data offline (ADR-0024). Push notifications. Background sync.
- A native app shell, app-store packaging.
- Redesigning tables as cards for phones: tables scroll in their region.
