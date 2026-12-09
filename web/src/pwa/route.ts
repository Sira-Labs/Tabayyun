/** What the service worker does with a request (spec 045, ADR-0024). A pure function, so that
 * the routing is tested without a worker.
 *
 * - `ignore`: not intercepted. The API, the health check, other origins and everything that
 *   is not a GET: the worker never answers these, also not with an error of its own.
 * - `navigation`: network; when that fails, the cached shell (`SHELL_URL`). The navigation's
 *   own URL (a link page's token) is never a cache key.
 * - `precached`: an asset of this build, answered from the cache under `key`, else the network.
 * - `network`: anything else goes to the network as if there were no worker. */
export type Route = { kind: "ignore" } | { kind: "navigation" } | { kind: "precached"; key: string } | { kind: "network" };

/** The one document the cache holds; every navigation falls back to it. */
export const SHELL_URL = "/index.html";

/** Caches of this app are named with this prefix and the build id. */
export const CACHE_PREFIX = "tabayyun-shell-";

export type RequestLike = { method: string; url: string; mode?: string };

const NEVER = /^\/(api|healthz)(\/|$)/;

export function routeRequest(request: RequestLike, origin: string, precache: ReadonlySet<string>): Route {
  if (request.method !== "GET") return { kind: "ignore" };
  let url: URL;
  try {
    url = new URL(request.url);
  } catch {
    return { kind: "ignore" };
  }
  if (url.origin !== origin || NEVER.test(url.pathname)) return { kind: "ignore" };
  if (request.mode === "navigate") return { kind: "navigation" };
  // A query string makes it another resource: only the bare path of a built asset is answered.
  if (url.search === "" && precache.has(url.pathname)) return { kind: "precached", key: url.pathname };
  return { kind: "network" };
}

/** The caches `activate` deletes: this app's, of other builds. */
export function staleCaches(names: readonly string[], current: string): string[] {
  return names.filter((name) => name.startsWith(CACHE_PREFIX) && name !== current);
}
