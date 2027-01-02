import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory } from "@tanstack/react-router";
import { render } from "@testing-library/react";
import { vi } from "vitest";
import { makeRouter } from "../router";
import { track } from "./settle";
import type { Me } from "../auth";
import type { Licence } from "../licence";
import type { Run } from "../types";
import { setWorkspaceId, type Workspace } from "../workspace";

export type Route = (url: string, init?: RequestInit) => unknown | Promise<unknown>;

/** JSON response helper. */
export function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

/** The signed-in user most tests run as: owner of the default org, signed in with Google. */
export const ME: Me = {
  user: { id: "u1", email: "ana@example.org", display_name: "Ana" },
  org: { id: "o1", name: "default" },
  role: "owner",
  sign_in_method: "google",
  passkey_fresh: false,
};

/** The one workspace most tests run in, where the signed-in owner is admin. */
export const WORKSPACE: Workspace = { id: "w1", name: "default", timezone: "UTC", created_at: "2026-10-01T00:00:00Z", role: "admin" };

/** What `/api/licence` answers unless a test says otherwise: licensing is off (spec 095),
 * as on every install without a public key. */
export const LICENCE_OFF: Licence = { state: "off", expires_at: null, days_left: null, warning: null, unlicensed_features: [] };

/** Stub `fetch` with a router function; a returned Response is passed through, anything else is JSON.
 * `/api/auth/me` answers `me` (the signed-in `ME` unless given), `/api/workspaces` the given
 * workspaces (`WORKSPACE` alone unless given), `/api/licence` the given licence (off unless
 * given). The stored workspace choice is cleared. */
export function stubFetch(
  route: Route,
  {
    me = ME,
    workspaces = [WORKSPACE],
    licence = LICENCE_OFF,
  }: {
    me?: Me | Response | (() => Me | Response);
    workspaces?: Workspace[] | (() => Workspace[]);
    licence?: Licence | Response | (() => Licence | Response);
  } = {},
) {
  setWorkspaceId(null);
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.pathname + input.search : input.url;
    if (url.startsWith("/api/version")) return json({ version: "0.1.0", env: "test", schema_revision: "0002" });
    if (url === "/api/auth/me") {
      const answer = typeof me === "function" ? me() : me;
      return answer instanceof Response ? answer.clone() : json(answer);
    }
    if (url === "/api/workspaces") return json(typeof workspaces === "function" ? workspaces() : workspaces);
    if (url === "/api/licence") {
      const answer = typeof licence === "function" ? licence() : licence;
      return answer instanceof Response ? answer.clone() : json(answer);
    }
    const out = await route(url, init);
    return out instanceof Response ? out : json(out);
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

/** Render the app at `path` with a fresh query client and memory history. */
export function renderApp(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = makeRouter(createMemoryHistory({ initialEntries: [path] }));
  track(router);
  const view = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { ...view, router, client };
}

/** A run with sensible defaults. */
export function makeRun(overrides: Partial<Run> = {}): Run {
  return {
    id: "11111111-1111-1111-1111-111111111111",
    trigger: "upload",
    status: "succeeded",
    window: { start: 1_767_225_600_000_000_000, end: 1_767_484_800_000_000_000 },
    now_ns: 1_767_484_800_000_000_000,
    started_at: "2026-01-01T00:00:00Z",
    finished_at: "2026-01-01T00:00:01Z",
    duration_ms: 950,
    stats: { n_samples: 72, n_findings: 0, skipped_checks: [] },
    series: [{ id: "22222222-2222-2222-2222-222222222222", external_id: "pump-1", score: 97.5 }],
    error: null,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}
