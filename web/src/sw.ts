/// <reference lib="webworker" />
// The service worker (spec 045, ADR-0024): it caches the application shell and nothing else.
// Built to /sw.js by the plugin in vite.config.ts, which injects the two constants below.
import { CACHE_PREFIX, SHELL_URL, routeRequest, staleCaches } from "./pwa/route";

/** Paths of the built shell: index.html, scripts, styles, icons, the manifest. */
declare const __PRECACHE__: string[];
/** A hash over the contents of those files: another build, another cache. */
declare const __BUILD_ID__: string;

const sw = self as unknown as ServiceWorkerGlobalScope;
const CACHE = `${CACHE_PREFIX}${__BUILD_ID__}`;
const ASSETS: ReadonlySet<string> = new Set(__PRECACHE__);

sw.addEventListener("install", (event) => {
  // Past the HTTP cache, so that the cache holds this build's files. No skipWaiting here: a
  // new version waits until the page asks for it (the update notice).
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(__PRECACHE__.map((path) => new Request(path, { cache: "reload" })))));
});

sw.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((names) => Promise.all(staleCaches(names, CACHE).map((name) => caches.delete(name))))
      .then(() => sw.clients.claim()),
  );
});

sw.addEventListener("message", (event) => {
  if ((event.data as { type?: unknown } | null)?.type === "skip-waiting") void sw.skipWaiting();
});

/** The cached shell for a navigation the network could not answer. Looked up under its own
 * URL, never the navigation's. A link page (`/share/…`) keeps the referrer policy the edge
 * gives it online. Without a cached shell the navigation fails as it would without a worker. */
async function shell(pathname: string): Promise<Response> {
  const cached = await (await caches.open(CACHE)).match(SHELL_URL);
  if (!cached) return Response.error();
  if (!pathname.startsWith("/share/")) return cached;
  const headers = new Headers(cached.headers);
  headers.set("Referrer-Policy", "no-referrer");
  return new Response(cached.body, { status: cached.status, statusText: cached.statusText, headers });
}

sw.addEventListener("fetch", (event) => {
  const { request } = event;
  const route = routeRequest(request, sw.location.origin, ASSETS);
  if (route.kind === "navigation") {
    event.respondWith(fetch(request).catch(() => shell(new URL(request.url).pathname)));
  } else if (route.kind === "precached") {
    event.respondWith(
      caches
        .open(CACHE)
        .then((cache) => cache.match(route.key))
        .then((hit) => hit ?? fetch(request)),
    );
  }
  // `ignore` and `network`: no respondWith, the browser fetches as if there were no worker.
});
