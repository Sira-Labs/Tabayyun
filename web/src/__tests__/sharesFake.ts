// Fixtures and fakes of the share tests (spec 041): the management API layered over a page's
// own fake backend, and the two doors a share is read through.
import { vi } from "vitest";
import type { Me } from "../auth";
import type { InboxFinding } from "../findingsInbox";
import type { Overview } from "../overview";
import type { ChartResponse, ProfileResponse } from "../seriesChart";
import type { NewShare, Share, ShareSummary, SharedIssue, SharedReport, SharedSeries, SharedWithMe, Subjects } from "../shares";
import type { Workspace } from "../workspace";
import { json } from "./helpers";
import { issueDetail } from "./reportsFake";

export const TOKEN = "tok-3nQ9xYbZ0aB1cD2eF3gH4iJ5kL6mN7oP8qR9sT0uV1w";
export const NED = { id: "00000000-0000-4000-8000-0000000000d4", name: "Ned", email: "ned@example.org" };
export const MIA = { id: "00000000-0000-4000-8000-0000000000d3", name: "Mia", email: "mia@example.org" };
export const CONTRACTORS = { id: "00000000-0000-4000-8000-0000000000e1", name: "Contractors" };

export function share(overrides: Partial<Share> = {}): Share {
  return {
    id: "50000000-0000-4000-8000-000000000001",
    resource_type: "series",
    resource_id: "5e7a1c2b-0000-4000-8000-000000000001",
    resource_name: "F-12",
    subject: { type: "link", id: null, name: null },
    role: "viewer",
    scope: { layer: "raw", window: null },
    label: null,
    expires_at: "2027-01-01T00:00:00Z",
    has_password: false,
    view_count: 0,
    last_viewed_at: null,
    created_by: { id: "u1", name: "Ana" },
    created_at: "2026-12-01T10:00:00Z",
    updated_at: "2026-12-01T10:00:00Z",
    state: "active",
    ended_at: null,
    ...overrides,
  };
}

type Sent = { method: string; url: string; headers: Record<string, string>; body: unknown };

/** The report the share tests share (spec 049), and two of its issues, newest first. */
export const REPORT_NAME = "Plant A, weekly";
export const NEW_ISSUE = "ffffffff-0000-4000-8000-000000000002";
export const OLD_ISSUE = "ffffffff-0000-4000-8000-000000000001";

/** An issue of a shared report as the door sends it: no trigger, no email, nobody's id. */
export function sharedIssue(id: string, windowStart: string, windowEnd: string, generatedAt: string): SharedIssue {
  const { content } = issueDetail();
  return {
    id,
    window_start: windowStart,
    window_end: windowEnd,
    generated_at: generatedAt,
    content: { ...content, generated_at: generatedAt, overview: { ...content.overview, window: { days: 7, start: windowStart, end: windowEnd } } },
  };
}

export const SHARED_ISSUES: SharedIssue[] = [
  sharedIssue(NEW_ISSUE, "2026-12-07", "2026-12-13", "2026-12-14T06:00:03Z"),
  sharedIssue(OLD_ISSUE, "2026-11-30", "2026-12-06", "2026-12-07T06:00:02Z"),
];

/** A shared report with the given issues in its list. */
export function sharedReport(issues: SharedIssue[] = SHARED_ISSUES, overrides: Partial<SharedReport> = {}): SharedReport {
  return {
    name: REPORT_NAME,
    days: 7,
    asset: "plant/a",
    source: null,
    issues: issues.map(({ id, window_start, window_end, generated_at }) => ({ id, window_start, window_end, generated_at })),
    ...overrides,
  };
}

export type SharesFake = {
  /** The workspace's shares, newest first; a revocation ends one. */
  shares: Share[];
  subjects: Subjects;
  /** The bodies of the creations, the ids revoked, the list requests and the searches. */
  created: NewShare[];
  revoked: string[];
  lists: URLSearchParams[];
  searches: string[];
  /** A refusal for the next creations while set. */
  onCreate?: (body: NewShare) => Response | undefined;
  /** How many shares a list page holds. */
  page: number;
};

function headersOf(init?: RequestInit): Record<string, string> {
  return Object.fromEntries(new Headers(init?.headers).entries());
}

/** The management API of spec 040 over `fake`; undefined for any other request. */
function manage(fake: SharesFake, url: string, init?: RequestInit): unknown {
  const [path = "", query = ""] = url.split("?");
  const q = new URLSearchParams(query);
  const method = init?.method ?? "GET";
  if (path === "/api/shares/subjects") {
    const asked = q.get("q") ?? "";
    fake.searches.push(asked);
    const has = (text: string) => text.toLowerCase().includes(asked.toLowerCase());
    return {
      users: fake.subjects.users.filter((u) => has(u.name) || has(u.email)),
      teams: fake.subjects.teams.filter((t) => has(t.name)),
    };
  }
  if (path === "/api/shares" && method === "GET") {
    fake.lists.push(q);
    const state = q.get("state") ?? "active";
    const wanted = fake.shares.filter(
      (s) =>
        (state === "all" || (state === "active") === (s.state === "active")) &&
        (!q.get("resource_type") || s.resource_type === q.get("resource_type")) &&
        (!q.get("resource_id") || s.resource_id === q.get("resource_id")),
    );
    const from = Number(q.get("cursor") ?? 0);
    const next = from + fake.page < wanted.length ? String(from + fake.page) : null;
    return { items: wanted.slice(from, from + fake.page), next };
  }
  if (path === "/api/shares" && method === "POST") {
    const body = JSON.parse(String(init?.body)) as NewShare;
    fake.created.push(body);
    const refused = fake.onCreate?.(body);
    if (refused) return refused;
    const subject =
      body.subject.type === "link"
        ? { type: "link" as const, id: null, name: null }
        : {
            type: body.subject.type,
            id: body.subject.id ?? null,
            name: [...fake.subjects.users, ...fake.subjects.teams].find((s) => s.id === body.subject.id)?.name ?? null,
          };
    const made = share({
      id: `50000000-0000-4000-8000-0000000001${String(fake.created.length).padStart(2, "0")}`,
      resource_type: body.resource_type,
      resource_id: body.resource_id ?? null,
      resource_name: body.resource_type === "series" ? "F-12" : body.resource_type === "report" ? REPORT_NAME : null,
      subject,
      scope: body.scope ?? {},
      label: body.label ?? null,
      expires_at: body.expires_at ?? (body.subject.type === "link" ? "2027-01-01T00:00:00Z" : null),
      has_password: !!body.password,
    });
    fake.shares = [made, ...fake.shares];
    return json(body.subject.type === "link" ? { ...made, token: TOKEN, path: `/share/${TOKEN}` } : made, 201);
  }
  if (path.startsWith("/api/shares/") && method === "DELETE") {
    const id = path.slice("/api/shares/".length);
    fake.revoked.push(id);
    fake.shares = fake.shares.map((s) => (s.id === id ? { ...s, state: "revoked", ended_at: "2026-12-04T00:00:00Z" } : s));
    return new Response(null, { status: 204 });
  }
  return undefined;
}

function urlOf(input: RequestInfo | URL): string {
  return typeof input === "string" ? input : input instanceof URL ? input.pathname + input.search : input.url;
}

/** Put the shares API in front of the `fetch` a page's own fake has stubbed. `as` replaces
 * who is signed in (the page fakes that take no role of their own). */
export function withShares(
  { shares = [], as }: { shares?: Share[]; as?: { me: Me; workspaces: Workspace[] } } = {},
): SharesFake {
  const fake: SharesFake = {
    shares,
    subjects: { users: [MIA, NED], teams: [CONTRACTORS] },
    created: [],
    revoked: [],
    lists: [],
    searches: [],
    page: 50,
  };
  const inner = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = urlOf(input);
      if (as && url === "/api/auth/me") return json(as.me);
      if (as && url === "/api/workspaces") return json(as.workspaces);
      const out = manage(fake, url, init);
      if (out === undefined) return inner(input, init);
      return out instanceof Response ? out : json(out);
    }),
  );
  return fake;
}

/** The refusal of a share request: `{detail, errors?}`. */
export function refusal(status: number, detail: string, field?: string, message?: string): Response {
  return json({ detail, ...(field ? { errors: [{ field, message: message ?? "" }] } : {}) }, status);
}

// ---- the doors ----

export const H = 3600e9;
export const T0 = 1_767_225_600_000_000_000;
export const FROM = T0 + 6 * H;
export const TO = T0 + 12 * H;

export function summary(overrides: Partial<ShareSummary> = {}): ShareSummary {
  return {
    resource_type: "series",
    resource_name: "F-12",
    scope: { layer: "raw", window: { from_ns: FROM, to_ns: TO } },
    role: "viewer",
    expires_at: "2027-01-01T00:00:00Z",
    workspace: "Plant North",
    window: { from_ns: FROM, to_ns: TO },
    ...overrides,
  };
}

export const SHARED_SERIES: SharedSeries = {
  id: "5e7a1c2b-0000-4000-8000-000000000001",
  external_id: "feeder-12",
  name: "F-12",
  unit: "kW",
  kind: "measurement",
  latest_score: { overall: 61, computed_at: "2026-01-04T00:00:00Z" },
  corrected_score: null,
  open_findings: 1,
  last_run_at: "2026-01-04T00:00:00Z",
  physical_min: 0,
  physical_max: 200,
};

/** The chart of a share whose window is `[FROM, TO)`: the extent is named only that far. */
export function sharedChart(q: URLSearchParams): ChartResponse {
  const from = Number(q.get("from") ?? FROM);
  const to = Number(q.get("to") ?? TO);
  return {
    window: { from: String(from), to: String(to) },
    extent: { start: String(FROM), end: String(TO) },
    layer: "raw",
    width_px: 1200,
    n_raw: 6,
    ts: [String(from), String(from + H)],
    values: [50, 51],
    quality: [],
  };
}

export const SHARED_PROFILE: ProfileResponse = {
  window: { from: String(FROM), to: String(TO) },
  profile: {
    n_samples: 6,
    n_finite: 6,
    expected_interval_ns: H,
    median: 50.5,
    mad: 1,
    p001: 50,
    p999: 51,
    min: 50,
    max: 51,
    resolution: 1,
    noise_mad: 0.5,
    dominant_period_ns: null,
    seasonal_strength: null,
  },
  quality_counts: { good: 6, uncertain: 0, bad: 0, estimated: 0 },
  band: null,
};

/** The `n`th finding of a share, as the door sends it: nobody assigned, no triage note. */
export function sharedFinding(n: number, overrides: Partial<InboxFinding> = {}): InboxFinding {
  return {
    id: `sf-${n}`,
    check_id: "tby.gap",
    series_id: SHARED_SERIES.id,
    series_name: "F-12",
    asset_path: null,
    dimension: "completeness",
    severity: "high",
    window: { start: FROM + H, end: FROM + 2 * H },
    score_impact: 1,
    summary: `Gap number ${n}`,
    evidence: {},
    status: "open",
    status_reason: null,
    status_at: null,
    muted_until: null,
    assignee: null,
    feedback: null,
    first_run_id: null,
    last_run_id: null,
    occurrences: 1,
    created_at: "2026-01-04T00:00:00Z",
    updated_at: "2026-01-04T00:00:00Z",
    ...overrides,
  };
}

export type DoorFake = {
  summary: ShareSummary;
  findings: InboxFinding[];
  overview: Overview | null;
  /** A report share: the issues behind the door (their list is the report's), and an answer
   * in place of a file while set. */
  issues: SharedIssue[] | null;
  report: Partial<SharedReport>;
  refuseFile: (() => Response) | null;
  /** The link's password, when it has one. */
  password: string | null;
  /** An answer in place of the door's own for every request while set (a dead link, a limit). */
  refuse: (() => Response) | null;
  /** Every request the door got. */
  sent: Sent[];
  charts: URLSearchParams[];
};

/** A door at `base` (`/api/share/{token}` or `/api/shared/{id}`) as a route function;
 * undefined for requests that are not the door's. */
export function door(base: string, overrides: Partial<DoorFake> = {}): { fake: DoorFake; route: (url: string, init?: RequestInit) => unknown } {
  const fake: DoorFake = {
    summary: summary(),
    findings: [],
    overview: null,
    issues: null,
    report: {},
    refuseFile: null,
    password: null,
    refuse: null,
    sent: [],
    charts: [],
    ...overrides,
  };
  const route = (url: string, init?: RequestInit): unknown => {
    const [path = "", query = ""] = url.split("?");
    if (path !== base && !path.startsWith(`${base}/`)) return undefined;
    const headers = headersOf(init);
    fake.sent.push({ method: init?.method ?? "GET", url, headers, body: init?.body ?? null });
    if (fake.refuse) return fake.refuse();
    if (fake.password !== null) {
      const presented = headers["x-tabayyun-share-password"];
      if (presented === undefined) return json({ detail: "password_required" }, 401);
      if (decodeURIComponent(presented) !== fake.password) return json({ detail: "password_wrong" }, 401);
    }
    const q = new URLSearchParams(query);
    const part = path.slice(base.length);
    if (part === "") return fake.summary;
    if (part === "/series") return SHARED_SERIES;
    if (part === "/chart") {
      fake.charts.push(q);
      return sharedChart(q);
    }
    if (part === "/profile") return SHARED_PROFILE;
    if (part === "/findings") {
      const from = Number(q.get("cursor") ?? 0);
      const limit = Number(q.get("limit") ?? 50);
      return { items: fake.findings.slice(from, from + limit), next_cursor: from + limit < fake.findings.length ? String(from + limit) : null };
    }
    if (part === "/overview") return fake.overview ?? json({ detail: "not found" }, 404);
    if (part === "/report" || part.startsWith("/report/")) {
      if (fake.issues === null) return json({ detail: "not found" }, 404);
      if (part === "/report") return sharedReport(fake.issues, fake.report);
      const [, id, file] = /^\/report\/issues\/([^/]+)(?:\/(series\.csv|report\.pdf))?$/.exec(part) ?? [];
      const found = fake.issues.find((i) => i.id === id);
      if (!found) return json({ detail: "share not found" }, 404);
      if (file === undefined) return found;
      if (fake.refuseFile) return fake.refuseFile();
      const name = `plant-a-weekly-${found.window_end}.${file === "report.pdf" ? "pdf" : "csv"}`;
      return new Response("x", {
        status: 200,
        headers: { "Content-Type": file === "report.pdf" ? "application/pdf" : "text/csv", "Content-Disposition": `attachment; filename="${name}"` },
      });
    }
    return json({ detail: "not found" }, 404);
  };
  return { fake, route };
}

export function grant(overrides: Partial<SharedWithMe> = {}): SharedWithMe {
  return {
    id: "50000000-0000-4000-8000-0000000000a1",
    resource_type: "series",
    resource_name: "F-12",
    workspace: "Plant North",
    scope: { layer: "raw", window: { from_ns: FROM, to_ns: TO } },
    role: "viewer",
    expires_at: null,
    via: "user",
    ...overrides,
  };
}
