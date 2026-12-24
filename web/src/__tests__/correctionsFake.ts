// A fake backend of the series page with corrections (spec 037), publications and downloads
// (spec 038), threshold suggestions (spec 039) and the estimated share (spec 062), shared by
// its tests.
import type { Correction, EstimationPreset, PreviewResponse } from "../corrections";
import type { EstimatedShare, SeriesGroup } from "../estimatedShare";
import type { Publication, PublishTarget } from "../publishing";
import type { ChartResponse, ProfileResponse } from "../seriesChart";
import type { ThresholdSuggestion } from "../suggestions";
import type { Finding, Series } from "../types";
import { json, stubFetch } from "./helpers";
import { PI_ID, asRole, detail } from "./sourcesFake";

export const SID = "5e7a1c2b-0000-4000-8000-000000000001";
export const H = 3600e9;
export const T0 = 1_767_225_600_000_000_000;
export const END = T0 + 72 * H;
export const FINDING_ID = "f0000000-0000-4000-8000-000000000001";

export function series(overrides: Partial<Series> = {}): Series {
  return {
    id: SID,
    source_id: PI_ID,
    external_id: "feeder-12",
    name: "F-12",
    unit: "kW",
    kind: "measurement",
    physical_min: 0,
    physical_max: 200,
    operational_min: null,
    operational_max: null,
    expected_interval_ns: H,
    metadata: {},
    latest_score: { overall: 61, computed_at: "2026-01-04T00:00:00Z" },
    corrected_score: null,
    open_findings: 1,
    n_runs: 3,
    last_run_at: "2026-01-04T00:00:00Z",
    ...overrides,
  };
}

export function chart(q: URLSearchParams): ChartResponse {
  const from = Number(q.get("from") ?? T0);
  const to = Number(q.get("to") ?? END);
  const layer = q.get("layer");
  return {
    window: { from: String(from), to: String(to) },
    extent: { start: String(T0), end: String(END) },
    layer: layer ?? "raw",
    ...(layer ? { layer_version: 3 } : {}),
    width_px: 1200,
    n_raw: 72,
    ts: [String(from), String(from + H)],
    values: layer ? [60, 61] : [50, 51],
    quality: [],
  };
}

export const PROFILE: ProfileResponse = {
  window: { from: String(T0), to: String(END) },
  profile: null,
  quality_counts: { good: 62, uncertain: 0, bad: 10, estimated: 0 },
  band: null,
};

export const FINDING: Finding = {
  id: FINDING_ID,
  check_id: "tby.gap",
  series_id: SID,
  dimension: "completeness",
  severity: "high",
  window: { start: T0 + 30 * H, end: T0 + 33 * H },
  score_impact: 1,
  summary: "gap of 3 h",
  evidence: {},
  status: "open",
  status_reason: null,
  first_run_id: null,
  last_run_id: null,
  occurrences: 1,
  created_at: "",
  updated_at: "",
};

export function correction(overrides: Partial<Correction> = {}): Correction {
  return {
    id: "c0000000-0000-4000-8000-000000000001",
    series_id: SID,
    version: 1,
    status: "computed",
    method: "impute.linear",
    params: { max_gap_ns: String(6 * H) },
    substitution: null,
    window: { from: String(T0 + 30 * H), to: String(T0 + 33 * H) },
    reason: "modem down, see ticket 4711",
    finding_id: null,
    base_version: null,
    stats: { rows: 3, changed: 0, added: 3, removed: 0, unrepaired: 0 },
    error: null,
    proposed_by: { id: "u1", name: "Ana" },
    decided_by: null,
    decision_note: null,
    created_at: "2026-01-04T08:00:00Z",
    computed_at: "2026-01-04T08:00:01Z",
    decided_at: null,
    ...overrides,
  };
}

export function preview(body: { from: string; to: string }): PreviewResponse {
  const from = Number(body.from);
  const to = Number(body.to);
  const pad = Math.floor((to - from) / 4);
  return {
    window: { from: String(from), to: String(to) },
    shown: { from: String(from - pad), to: String(to + pad) },
    base_version: null,
    stats: { rows: 3, changed: 0, added: 12, removed: 0, unrepaired: 0 },
    ranges: [{ from: String(from), to: String(to), changed: 0, added: 12, removed: 0 }],
    before: { ts: [String(from - pad), String(to)], values: [1, 4], n_raw: 2 },
    after: { ts: [String(from - pad), String(from), String(to)], values: [1, 2, 4], n_raw: 3 },
  };
}

/** The estimation presets of `GET /api/corrections/presets` (spec 057), as the API sends them. */
export const ESTIMATION_PRESETS: EstimationPreset[] = [
  {
    id: "ubp",
    name: "UBP",
    standard: "NAESB UBP (Unbundled Metering) guideline, estimation",
    summary: "Gaps of up to 2 hours linearly interpolated; what is left from the same weekday of the 52 weeks around it.",
    steps: [
      {
        method: "impute.linear",
        params: { max_gap_ns: String(2 * H) },
        code: "estimated",
        source: "UBP estimation guideline: gaps ≤ 2 h linearly interpolated",
      },
      {
        method: "impute.like_day",
        params: { days: 52, same_weekday: true },
        code: "estimated",
        source: "UBP estimation guideline: longer gaps from same weekdays, up to a year of history",
      },
    ],
  },
  {
    id: "aemo",
    name: "AEMO",
    standard: "AEMO Metrology Procedure Part B §10.4 (substitution types)",
    summary: "Type 17 linear interpolation up to 2 hours, 14 like-day, 15 average like-day, 51 previous-year like day, 19 zero.",
    steps: [
      {
        method: "impute.linear",
        params: { max_gap_ns: String(2 * H) },
        code: "17",
        source: "AEMO Metrology Part B: substitution type 17, linear interpolation ≤ 2 h",
      },
      {
        method: "impute.like_day",
        params: { days: 4, same_weekday: true },
        code: "14",
        source: "AEMO: substitution type 14, like-day (the same weekday, as the built-in equivalent)",
      },
      {
        method: "impute.like_day",
        params: { days: 4 },
        code: "15",
        source: "AEMO: substitution type 15, average like-day",
      },
      {
        method: "impute.previous_year",
        params: { years: 1 },
        code: "51",
        source: "AEMO: substitution type 51, previous-year like day",
      },
      { method: "impute.zero", params: {}, code: "19", source: "AEMO: substitution type 19, zero" },
    ],
  },
];

export const TARGET_ID = "70000000-0000-4000-8000-000000000001";

export function target(overrides: Partial<PublishTarget> = {}): PublishTarget {
  return {
    id: TARGET_ID,
    name: "Billing export",
    type: "parquet",
    config: { folder: "billing" },
    enabled: true,
    created_at: "2026-01-02T00:00:00Z",
    updated_at: "2026-01-02T00:00:00Z",
    ...overrides,
  };
}

export function publication(overrides: Partial<Publication> = {}): Publication {
  return {
    id: "b0000000-0000-4000-8000-000000000001",
    series_id: SID,
    target: { id: TARGET_ID, name: "Billing export", type: "parquet" },
    correction_id: "c0000000-0000-4000-8000-000000000001",
    version: 3,
    status: "published",
    rows: 1234,
    location: `w1/billing/${SID}.parquet`,
    error: null,
    requested_by: { id: "u1", name: "Ana" },
    created_at: "2026-01-04T09:00:00Z",
    finished_at: "2026-01-04T09:00:02Z",
    ...overrides,
  };
}

export function suggestion(overrides: Partial<ThresholdSuggestion> = {}): ThresholdSuggestion {
  return {
    id: "d0000000-0000-4000-8000-000000000001",
    series_id: SID,
    check_id: "tby.flatline",
    direction: "loosen",
    status: "open",
    series_name: "F-12",
    evidence: { window_days: 90, false_positives: 3, rejected_corrections: 1, approved_corrections: 0, last_signal_at: "2026-01-03T10:00:00+00:00" },
    suite: null,
    param: null,
    current_value: null,
    suggested_value: null,
    effect: null,
    acceptable: false,
    created_at: "2026-01-04T03:23:00Z",
    updated_at: "2026-01-04T03:23:00Z",
    decided_by: null,
    decided_at: null,
    decision_note: null,
    ...overrides,
  };
}

export const SUITE = { id: "50000000-0000-4000-8000-000000000001", name: "Plant, hourly" };

/** A suggestion with a value (spec 086): the spike threshold from 5 to 6.3. */
export function valued(overrides: Partial<ThresholdSuggestion> = {}): ThresholdSuggestion {
  return suggestion({
    id: "d0000000-0000-4000-8000-000000000003",
    check_id: "tby.spikes",
    suite: SUITE,
    param: "t",
    current_value: 5,
    suggested_value: 6.3,
    effect: { findings: 9, silenced: 4, silenced_confirmed: 0, capped: false },
    acceptable: true,
    ...overrides,
  });
}

export const METER_ID = "90000000-0000-4000-8000-000000000001";
export const REGISTER_ID = "5e7a1c2b-0000-4000-8000-000000000002";

/** A metering group whose `interval` member is the page's series and whose `register` is another. */
export function meteringGroup(overrides: Partial<SeriesGroup> = {}): SeriesGroup {
  return {
    id: METER_ID,
    name: "Feeder 12 meter",
    kind: "metering",
    members: [
      { series_id: SID, external_id: "feeder-12", role: "interval" },
      { series_id: REGISTER_ID, external_id: "feeder-12-reg", role: "register" },
    ],
    ...overrides,
  };
}

export function estimatedShare(overrides: Partial<EstimatedShare> = {}): EstimatedShare {
  return {
    group_id: METER_ID,
    group_name: "Feeder 12 meter",
    series_id: SID,
    external_id: "feeder-12",
    year: 2026,
    timezone: "Europe/Berlin",
    layer: "raw",
    layer_version: null,
    months: [
      { month: "2026-01", intervals: 2976, estimated: 12, share: 12 / 2976 },
      { month: "2026-02", intervals: 2688, estimated: 0, share: 0 },
    ],
    ...overrides,
  };
}

type Body = Record<string, unknown>;

export type Fake = {
  /** The corrections the API holds, newest first; tests change them between reads. */
  corrections: Correction[];
  series: Series;
  charts: URLSearchParams[];
  profiles: URLSearchParams[];
  seriesReads: number;
  lists: number;
  previews: Body[];
  proposals: Body[];
  decisions: { id: string; action: string; body: Body }[];
  /** The workspace's publish targets and the series' publications, newest first. */
  targets: PublishTarget[];
  publications: Publication[];
  publicationReads: number;
  publishes: Body[];
  exports: URLSearchParams[];
  /** The series' open threshold suggestions, and the dismissals and accepts sent. */
  suggestions: ThresholdSuggestion[];
  suggestionReads: number;
  dismissals: { id: string; body: Body }[];
  accepts: { id: string; body: Body }[];
  onAccept?: (id: string) => unknown;
  /** The series' groups (spec 062): only a metering group whose interval member is the series
   * shows the estimated share. The share requests made, in order. */
  groups: SeriesGroup[];
  groupReads: number;
  shareRequests: { group: string; params: URLSearchParams }[];
  onDismiss?: (id: string) => unknown;
  /** Answers that replace the default ones, each used for every request while set. */
  onChart?: (q: URLSearchParams) => unknown;
  onGroups?: () => unknown;
  onShare?: (groupId: string, q: URLSearchParams) => unknown;
  onPreview?: (body: Body) => unknown;
  onPropose?: (body: Body) => unknown;
  onDecide?: (id: string, action: string) => unknown;
  onPublish?: (body: Body) => unknown;
  onExport?: (q: URLSearchParams) => unknown;
  /** The answer of `GET /api/corrections/presets` (spec 063); the fixed list when unset. */
  onPresets?: () => unknown;
};

/** The series page's backend; `role` is the caller's role in the workspace. */
export function backend({
  role = "editor",
  corrections = [],
  targets = [],
  publications = [],
  suggestions = [],
  groups = [],
}: {
  role?: "viewer" | "editor" | "admin";
  corrections?: Correction[];
  targets?: PublishTarget[];
  publications?: Publication[];
  suggestions?: ThresholdSuggestion[];
  groups?: SeriesGroup[];
} = {}): Fake {
  const fake: Fake = {
    corrections,
    series: series(),
    charts: [],
    profiles: [],
    seriesReads: 0,
    lists: 0,
    previews: [],
    proposals: [],
    decisions: [],
    targets,
    publications,
    publicationReads: 0,
    publishes: [],
    exports: [],
    suggestions,
    suggestionReads: 0,
    dismissals: [],
    accepts: [],
    groups,
    groupReads: 0,
    shareRequests: [],
  };
  const bodyOf = (init?: RequestInit) => JSON.parse(String(init?.body ?? "{}")) as Body;
  stubFetch((url, init) => {
    const [path = "", query = ""] = url.split("?");
    const q = new URLSearchParams(query);
    const method = init?.method ?? "GET";
    if (path === `/api/series/${SID}`) {
      fake.seriesReads += 1;
      return fake.series;
    }
    if (path === `/api/sources/${PI_ID}`) return detail();
    if (path === `/api/series/${SID}/chart`) {
      fake.charts.push(q);
      return fake.onChart ? fake.onChart(q) : chart(q);
    }
    if (path === `/api/series/${SID}/profile`) {
      fake.profiles.push(q);
      return q.get("layer") ? { ...PROFILE, layer: q.get("layer"), layer_version: 3 } : PROFILE;
    }
    if (path === `/api/series/${SID}/baselines`) return { items: [], next_cursor: null };
    if (path === "/api/findings") return { items: [FINDING], next_cursor: null };
    if (path === `/api/series/${SID}/corrections/preview` && method === "POST") {
      const body = bodyOf(init);
      fake.previews.push(body);
      return fake.onPreview ? fake.onPreview(body) : preview(body as { from: string; to: string });
    }
    if (path === `/api/series/${SID}/corrections` && method === "POST") {
      const body = bodyOf(init);
      fake.proposals.push(body);
      if (fake.onPropose) return fake.onPropose(body);
      const made = correction({
        id: `c0000000-0000-4000-8000-00000000000${fake.corrections.length + 2}`,
        version: fake.corrections.length + 1,
        status: "proposed",
        method: String(body.method),
        params: body.params as Correction["params"],
        window: { from: String(body.from), to: String(body.to) },
        reason: String(body.reason),
        finding_id: (body.finding_id as string | null) ?? null,
        stats: null,
        computed_at: null,
      });
      fake.corrections = [made, ...fake.corrections];
      return json(made, 201);
    }
    if (path === `/api/series/${SID}/corrections`) {
      fake.lists += 1;
      return { items: fake.corrections, next_cursor: null };
    }
    if (path === "/api/corrections/presets") {
      if (fake.onPresets) return fake.onPresets();
      return { items: ESTIMATION_PRESETS };
    }
    if (path === "/api/publish-targets") return { items: fake.targets };
    if (path === `/api/series/${SID}/publications`) {
      fake.publicationReads += 1;
      return { items: fake.publications };
    }
    if (path === `/api/series/${SID}/publish` && method === "POST") {
      const body = bodyOf(init);
      fake.publishes.push(body);
      if (fake.onPublish) return fake.onPublish(body);
      const to = fake.targets.find((t) => t.id === body.target_id)!;
      const made = publication({
        id: `b0000000-0000-4000-8000-0000000000${10 + fake.publications.length}`,
        target: { id: to.id, name: to.name, type: to.type },
        correction_id: null,
        status: "queued",
        version: null,
        rows: null,
        location: null,
        finished_at: null,
      });
      fake.publications = [made, ...fake.publications];
      return json(made, 202);
    }
    if (path === `/api/series/${SID}/export`) {
      fake.exports.push(q);
      if (fake.onExport) return fake.onExport(q);
      const format = q.get("format") ?? "parquet";
      const layer = q.get("layer") ? "corrected-v3" : "raw";
      return new Response("file", { headers: { "Content-Disposition": `attachment; filename="f-12-${layer}.${format}"` } });
    }
    if (path === `/api/series/${SID}/threshold-suggestions`) {
      fake.suggestionReads += 1;
      return { items: fake.suggestions };
    }
    if (path === "/api/series-groups") {
      fake.groupReads += 1;
      if (fake.onGroups) return fake.onGroups();
      const sid = q.get("series_id");
      // Like the API: the groups one series belongs to, or all of them.
      const items = sid ? fake.groups.filter((g) => g.members.some((m) => m.series_id === sid)) : fake.groups;
      return { items, next_cursor: null };
    }
    const shareUrl = /^\/api\/series-groups\/([^/]+)\/estimated-share$/.exec(path);
    if (shareUrl) {
      const [, groupId = ""] = shareUrl;
      fake.shareRequests.push({ group: groupId, params: q });
      if (fake.onShare) return fake.onShare(groupId, q);
      const group = fake.groups.find((g) => g.id === groupId);
      if (!group) return json({ detail: "series group not found" }, 404);
      const layer = q.get("layer") === "corrected@latest" ? "corrected@latest" : "raw";
      return estimatedShare({
        group_id: group.id,
        group_name: group.name,
        year: Number(q.get("year") ?? 2026),
        layer,
        layer_version: layer === "raw" ? null : 3,
      });
    }
    const dismissed = /^\/api\/threshold-suggestions\/([^/]+)\/(dismiss|accept)$/.exec(path);
    if (dismissed && method === "POST") {
      const [, id = "", decision] = dismissed;
      const body = bodyOf(init);
      const accepting = decision === "accept";
      (accepting ? fake.accepts : fake.dismissals).push({ id, body });
      if (accepting && fake.onAccept) return fake.onAccept(id);
      if (!accepting && fake.onDismiss) return fake.onDismiss(id);
      const found = fake.suggestions.find((s) => s.id === id);
      if (!found) return json({ detail: "not found" }, 404);
      fake.suggestions = fake.suggestions.filter((s) => s.id !== id);
      return {
        ...found,
        status: accepting ? "accepted" : "dismissed",
        acceptable: false,
        decided_by: { id: "u1", name: "Ana" },
        decided_at: "2026-01-04T09:00:00Z",
        decision_note: (body.note as string | null) ?? null,
      };
    }
    const one = /^\/api\/corrections\/([^/]+)(?:\/(approve|reject))?$/.exec(path);
    if (one) {
      const [, id = "", action] = one;
      const found = fake.corrections.find((c) => c.id === id);
      if (!found) return json({ detail: "not found" }, 404);
      const ranges = [{ from: found.window.from, to: found.window.to, changed: 0, added: 3, removed: 0 }];
      if (!action) return { ...found, ranges };
      fake.decisions.push({ id, action, body: bodyOf(init) });
      if (fake.onDecide) return fake.onDecide(id, action);
      const decided: Correction = {
        ...found,
        status: action === "approve" ? "approved" : "rejected",
        decided_by: { id: "u1", name: "Ana" },
        decision_note: (bodyOf(init).note as string | null) ?? null,
        decided_at: "2026-01-04T09:00:00Z",
      };
      fake.corrections = fake.corrections.map((c) => (c.id === id ? decided : c));
      return { ...decided, ranges };
    }
    throw new Error(`unexpected ${method} ${url}`);
  }, asRole(role));
  return fake;
}
