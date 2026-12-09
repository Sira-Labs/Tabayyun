import { describe, expect, it } from "vitest";
import { CACHE_PREFIX, SHELL_URL, routeRequest, staleCaches } from "../pwa/route";

const ORIGIN = "https://tabayyun.example";
const PRECACHE = new Set(["/index.html", "/assets/index-abc123.js", "/assets/index-abc123.css", "/icon-192.png", "/manifest.webmanifest"]);
const get = (path: string, mode = "cors") => routeRequest({ method: "GET", url: path.startsWith("http") ? path : ORIGIN + path, mode }, ORIGIN, PRECACHE);

describe("the service worker's routing (spec 045)", () => {
  it("never intercepts the API or the health check, whatever the request", () => {
    for (const path of ["/api/runs", "/api/auth/me", "/api/share/tok3n/chart?from=1", "/api", "/healthz", "/api/events?workspace=w1"]) {
      expect(get(path)).toEqual({ kind: "ignore" });
      expect(get(path, "navigate")).toEqual({ kind: "ignore" });
      expect(get(path, "same-origin")).toEqual({ kind: "ignore" });
    }
    // Sign-in and the passkey page are navigations into the API: the shell must not answer them.
    expect(get("/api/auth/login?method=google&next=%2F", "navigate")).toEqual({ kind: "ignore" });
    expect(get("/api/auth/passkeys", "navigate")).toEqual({ kind: "ignore" });
  });

  it("does not intercept other origins or anything but a GET", () => {
    expect(get("https://idp.example/realms/tabayyun", "navigate")).toEqual({ kind: "ignore" });
    expect(get("https://cdn.example/assets/index-abc123.js")).toEqual({ kind: "ignore" });
    for (const method of ["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]) {
      expect(routeRequest({ method, url: `${ORIGIN}/runs`, mode: "navigate" }, ORIGIN, PRECACHE)).toEqual({ kind: "ignore" });
      expect(routeRequest({ method, url: `${ORIGIN}/assets/index-abc123.js`, mode: "cors" }, ORIGIN, PRECACHE)).toEqual({ kind: "ignore" });
    }
    expect(routeRequest({ method: "GET", url: "not a url" }, ORIGIN, PRECACHE)).toEqual({ kind: "ignore" });
  });

  it("answers a navigation from the network, with the shell as the fallback", () => {
    for (const path of ["/", "/findings?status=open", "/series/abc", "/login?next=%2Fruns", "/no/such/page", "/index.html", "/manifest.webmanifest"]) {
      expect(get(path, "navigate")).toEqual({ kind: "navigation" });
    }
    // The fallback is one document under its own URL, and it is in the precache list.
    expect(SHELL_URL).toBe("/index.html");
    expect(PRECACHE.has(SHELL_URL)).toBe(true);
  });

  it("never makes a /share/ URL a cache key", () => {
    const token = "/share/s3cr3t-t0ken";
    // The navigation carries no key at all: the worker looks up SHELL_URL.
    expect(get(token, "navigate")).toEqual({ kind: "navigation" });
    // Whatever else is asked for under /share/ goes to the network.
    expect(get(token)).toEqual({ kind: "network" });
    expect(get(`${token}/anything.js`)).toEqual({ kind: "network" });
    // Even a precache list that named it by mistake could only name its own entries as keys.
    const route = get("/assets/index-abc123.js");
    expect(route.kind === "precached" && PRECACHE.has(route.key)).toBe(true);
  });

  it("answers a precached asset from the cache under its path", () => {
    for (const path of PRECACHE) expect(get(path)).toEqual({ kind: "precached", key: path });
    expect(get("/assets/index-abc123.js", "no-cors")).toEqual({ kind: "precached", key: "/assets/index-abc123.js" });
    // With a query string it is another resource.
    expect(get("/assets/index-abc123.js?v=2")).toEqual({ kind: "network" });
  });

  it("leaves anything else to the network", () => {
    for (const path of ["/assets/index-old999.js", "/version.json", "/sw.js", "/favicon.ico", "/apiary.png", "/healthzz"]) {
      expect(get(path)).toEqual({ kind: "network" });
    }
  });

  it("deletes the caches of other builds, and only this app's", () => {
    const current = `${CACHE_PREFIX}b2`;
    expect(staleCaches([`${CACHE_PREFIX}b1`, current, "someone-elses", `${CACHE_PREFIX}b0`], current)).toEqual([`${CACHE_PREFIX}b1`, `${CACHE_PREFIX}b0`]);
    expect(staleCaches([current], current)).toEqual([]);
  });
});
