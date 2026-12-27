// Fixtures of the asset types pages' tests (spec 089): a fake backend that keeps asset types
// and which series is of which.
import type { AssetType, SeriesThresholds } from "../assetTypes";
import type { SeriesSummary } from "../types";
import { json } from "./helpers";
import { bodyOf } from "./suitesFake";

export const PUMP_ID = "aaaaaaaa-0000-0000-0000-000000000001";
export const FAN_ID = "aaaaaaaa-0000-0000-0000-000000000002";

export function assetType(overrides: Partial<AssetType> = {}): AssetType {
  return {
    id: PUMP_ID,
    name: "Pump pressure",
    description: "Discharge pressure of the centrifugal pumps",
    thresholds: { spike: { threshold: 8 } },
    version: 3,
    series: 1,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-02T00:00:00Z",
    ...overrides,
  };
}

export function seriesRow(id: string, name: string): SeriesSummary {
  return { id, source_id: "src", external_id: `${name}.PV`, name, unit: "bar", kind: "measurement", latest_score: null, open_findings: 0, last_run_at: null };
}

export const SERIES = [seriesRow("s1", "P-101.PT"), seriesRow("s2", "P-102.PT"), seriesRow("s3", "F-7.I")];

export type Sent = { method: string; url: string; body: unknown };

/** A fake backend for the asset types routes. `of` says which series is of which type;
 * `refuse` answers the next change instead of applying it. */
export function assetTypesBackend(initial: AssetType[] = [assetType()], of: Record<string, string> = { s1: PUMP_ID }) {
  const state = { types: initial, of: { ...of }, sent: [] as Sent[], refuse: null as Response | null };
  const counted = (t: AssetType): AssetType => ({ ...t, series: Object.values(state.of).filter((id) => id === t.id).length });
  const route = (url: string, init?: RequestInit): unknown => {
    const method = init?.method ?? "GET";
    const [path = "", query = ""] = url.split("?");
    const q = new URLSearchParams(query);
    const body = bodyOf(init) as Record<string, unknown> | null;
    if (method !== "GET") {
      state.sent.push({ method, url, body });
      if (state.refuse) {
        const answer = state.refuse;
        state.refuse = null;
        return answer;
      }
    }
    if (path === "/api/asset-types" && method === "GET") return { items: state.types.map(counted) };
    if (path === "/api/asset-types" && method === "POST") {
      const made = assetType({ id: FAN_ID, name: String(body?.name), description: (body?.description as string | null) ?? null, thresholds: {}, version: 1 });
      state.types = [...state.types, made];
      return json(counted(made), 201);
    }
    if (path === "/api/series" && method === "GET") {
      const type = q.get("asset_type_id");
      const text = (q.get("q") ?? "").toLowerCase();
      const items = SERIES.filter((s) => (type ? state.of[s.id] === type : s.name.toLowerCase().includes(text)));
      return { items, next_cursor: null };
    }
    const [, id, rest] = /^\/api\/asset-types\/([^/]+)(\/series)?$/.exec(path) ?? [];
    const found = state.types.find((t) => t.id === id);
    if (!id) return undefined;
    if (!found) return json({ detail: "not found" }, 404);
    if (rest && method === "PUT") {
      for (const s of body?.series_ids as string[]) state.of[s] = id;
      return { assigned: (body?.series_ids as string[]).length };
    }
    if (rest && method === "DELETE") {
      for (const s of body?.series_ids as string[]) delete state.of[s];
      return { removed: (body?.series_ids as string[]).length };
    }
    if (method === "GET") return counted(found);
    if (method === "DELETE") {
      state.types = state.types.filter((t) => t.id !== id);
      return new Response(null, { status: 204 });
    }
    if (method === "PATCH") {
      const changed = { ...found, ...body, version: body && "thresholds" in body ? found.version + 1 : found.version } as AssetType;
      state.types = state.types.map((t) => (t.id === id ? changed : t));
      return counted(changed);
    }
    return undefined;
  };
  return { state, route };
}

/** How the suite of `suitesFake` resolves for one series of the plant. */
export const WHY: SeriesThresholds = {
  series: { id: "s1", name: "P-101.PT", asset_type: { id: PUMP_ID, name: "Pump pressure" } },
  checks: [
    {
      id: "spike",
      runs: true,
      rule: 1,
      thresholds: [
        { param: "threshold", value: 8, source: "template", note: null, asset_type: { id: PUMP_ID, name: "Pump pressure" }, rule: null },
        { param: "window", value: 11, source: "rule", note: null, asset_type: null, rule: 1 },
        { param: "two_sided", value: false, source: "override", note: null, asset_type: null, rule: null },
      ],
    },
    {
      id: "range",
      runs: true,
      rule: null,
      thresholds: [
        { param: "min", value: null, source: "metadata", note: "the series' physical minimum", asset_type: null, rule: null },
        { param: "max", value: null, source: "baseline", note: "learned", asset_type: null, rule: null },
        { param: "mode", value: "physical", source: "default", note: null, asset_type: null, rule: null },
      ],
    },
    { id: "flat", runs: false, rule: 0, thresholds: [] },
  ],
};
