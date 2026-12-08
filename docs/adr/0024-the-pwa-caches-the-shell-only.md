# ADR-0024: The installed app caches its shell and nothing else

- **Status:** Accepted
- **Date:** 2026-12-08
- **Deciders:** maintainers (standing decision on technical design)

## Context

Story S12-6 asks for a PWA manifest, an install prompt and an offline shell, "done when
Lighthouse's PWA audit passes". Three things have to be decided before a service worker is
written:

- A service worker can answer any request of its origin from a cache. Tabayyun's data is a
  tenant's measurements and findings behind a session; a link page holds a token in its URL.
- The web app has no build-time PWA tooling; Workbox and `vite-plugin-pwa` would be new
  dependencies in the supply chain of every page load.
- Lighthouse removed its PWA category in version 12 (2024). There is no "PWA pass" to get.

## Decision

- **The service worker caches the application shell only**: `index.html`, the built scripts
  and styles, the icons and the manifest. Requests to `/api/*` and `/healthz` are never
  intercepted and never stored. Offline, the app opens, says it is offline, and shows no
  data it does not have in memory.
- **A navigation is answered from the network first** and from the cached `index.html` when
  the network fails. The cache holds that one document under its own URL; a navigation's URL
  (a link page's token) is never a cache key.
- **The worker is written by hand** (one file, built by Vite with the list of built assets
  injected) and has unit tests for its routing; no Workbox.
- **A new version waits** until the user reloads from a notice in the page; nothing reloads
  under a form.
- **"Done" is installability as Chromium reports it** (`Page.getInstallabilityErrors` empty),
  a worker in control, and the shell rendering offline, checked by a script in the
  repository; this replaces the roadmap's Lighthouse wording.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Cache API responses for offline reading | data offline | tenant data in a browser cache that outlives the session; stale findings shown as current | a data-quality tool must not show old data as if it were now |
| Workbox / `vite-plugin-pwa` | less code | dependencies, generated code, more than the shell by default | forty lines do it |
| No service worker, manifest only | simplest | no offline shell; Chromium's install criteria vary without one | the story asks for the shell |
| Auto-update with `skipWaiting` on install | always current | reloads assets under an open form or dialog | the notice costs one click |

## Consequences

- Signing out needs no cache clearing: nothing of a user is cached.
- A deploy changes the worker's asset list; old caches are deleted when the new worker
  takes over.
- Offline reading of findings, if ever wanted, is a new decision with its own storage rules.
