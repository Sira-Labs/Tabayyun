// Asset types (spec 089): kinds of series with thresholds that every suite's run lays under
// its own values; types and API calls of their pages, of the series' panel and of the suite
// page's "Why this threshold".
import { ApiError, apiGet, apiSend } from "./api";
import type { Page, SeriesSummary } from "./types";

/** Values for parameters of single-series checks, by check id. */
export type AssetTypeThresholds = Record<string, Record<string, unknown>>;

export type AssetType = {
  id: string;
  name: string;
  description: string | null;
  thresholds: AssetTypeThresholds;
  /** 1 on creation, one more with every change of the thresholds. */
  version: number;
  /** The number of series of the type. */
  series: number;
  created_at: string;
  updated_at: string;
};

export type AssetTypeRef = { id: string; name: string };

/** Where a parameter's value on one series comes from, strongest first. */
export type SeriesThresholdSource = "rule" | "override" | "template" | "metadata" | "baseline" | "default";

/** One parameter of a suite's check on one series: the value that applies and why. */
export type SeriesThreshold = {
  param: string;
  value: unknown;
  source: SeriesThresholdSource;
  note: string | null;
  /** The asset type, for the source `template`. */
  asset_type: AssetTypeRef | null;
  /** The rule's index from 0, for the source `rule`. */
  rule: number | null;
};

/** One enabled check of a suite on one series; `runs` is false when a rule skips it there. */
export type SeriesCheck = { id: string; runs: boolean; rule: number | null; thresholds: SeriesThreshold[] };

export type SeriesThresholds = {
  series: { id: string; name: string; asset_type: AssetTypeRef | null };
  checks: SeriesCheck[];
};

/** The words of a source's badge: "rule 2", "suite", "asset type: Pump pressure". */
export function sourceLabel(t: Pick<SeriesThreshold, "source" | "rule" | "asset_type">): string {
  if (t.source === "rule") return `rule ${(t.rule ?? 0) + 1}`;
  if (t.source === "override") return "suite";
  if (t.source === "template") return `asset type: ${t.asset_type?.name ?? "?"}`;
  return t.source;
}

const ERROR_TEXT: Record<string, string> = {
  invalid_name: "Give the asset type a name of 1 to 100 characters.",
  name_taken: "Another asset type of this workspace has this name.",
  invalid_description: "The description can be at most 500 characters.",
  too_many: "This workspace has 200 asset types, which is the most it can have.",
  series_not_found: "One of the series is not in this workspace (any more).",
  "not found": "This asset type does not exist (any more).",
  version_conflict: "Someone else changed these thresholds meanwhile. They were loaded again: check them and set your value again.",
};

/** What a refused change of an asset type says. Refused thresholds name the place and what is
 * wrong there (`thresholds[tby.spikes].t: …`). */
export function assetTypeErrorText(error: unknown): string {
  if (!(error instanceof ApiError)) return error instanceof Error ? error.message : String(error);
  if (error.status === 403) return "You need the editor role to change asset types.";
  const body = error.body as { detail?: unknown; place?: unknown; message?: unknown } | null;
  if (body?.detail === "invalid_thresholds" && typeof body.message === "string") {
    return typeof body.place === "string" ? `${body.place}: ${body.message}` : body.message;
  }
  return (typeof body?.detail === "string" && ERROR_TEXT[body.detail]) || error.message;
}

/** The value a parameter's input holds, as the API takes it: a number, true or false, JSON
 * in brackets or quotes, else the text itself. Empty means "not set". */
export function parseValue(text: string): unknown {
  const trimmed = text.trim();
  if (trimmed === "") return undefined;
  try {
    return JSON.parse(trimmed) as unknown;
  } catch {
    return trimmed;
  }
}

/** The thresholds with one parameter of one check set, or cleared when `value` is undefined;
 * a check left without parameters is dropped. */
export function withThreshold(thresholds: AssetTypeThresholds, check: string, param: string, value: unknown): AssetTypeThresholds {
  const params = { ...(thresholds[check] ?? {}) };
  if (value === undefined) delete params[param];
  else params[param] = value;
  const rest = Object.fromEntries(Object.entries(thresholds).filter(([id]) => id !== check));
  return Object.keys(params).length > 0 ? { ...thresholds, [check]: params } : rest;
}

const base = (id: string) => `/api/asset-types/${encodeURIComponent(id)}`;

export const assetTypesApi = {
  list: () => apiGet<{ items: AssetType[] }>("/api/asset-types"),
  get: (id: string) => apiGet<AssetType>(base(id)),
  create: (body: { name: string; description?: string | null }) => apiSend<AssetType>("POST", "/api/asset-types", body),
  /** `version` with `thresholds`: the version they were read at; 409 when they changed since. */
  update: (id: string, body: Partial<Pick<AssetType, "name" | "description" | "thresholds" | "version">>) =>
    apiSend<AssetType>("PATCH", base(id), body),
  remove: (id: string) => apiSend<void>("DELETE", base(id)),
  assign: (id: string, seriesIds: string[]) => apiSend<{ assigned: number }>("PUT", `${base(id)}/series`, { series_ids: seriesIds }),
  unassign: (id: string, seriesIds: string[]) => apiSend<{ removed: number }>("DELETE", `${base(id)}/series`, { series_ids: seriesIds }),
  /** The series of the type, by name (the first 200). */
  series: (id: string) => apiGet<Page<SeriesSummary>>(`/api/series?asset_type_id=${encodeURIComponent(id)}&limit=200`),
  /** The series catalogue filtered by name, for the picker. */
  search: (q: string) => apiGet<Page<SeriesSummary>>(`/api/series?${new URLSearchParams({ q, limit: "20" }).toString()}`),
  /** Set or clear the asset type of one series. */
  setForSeries: (seriesId: string, typeId: string | null) =>
    apiSend<unknown>("PATCH", `/api/series/${encodeURIComponent(seriesId)}`, { asset_type_id: typeId }),
  /** How a suite's next run resolves its checks for one series. */
  why: (suiteId: string, seriesId: string) =>
    apiGet<SeriesThresholds>(`/api/suites/${encodeURIComponent(suiteId)}/thresholds?series_id=${encodeURIComponent(seriesId)}`),
};

export const listKey = ["asset-types", "list"];
export const typeKey = (id: string) => ["asset-types", id, "detail"];
export const typeSeriesKey = (id: string) => ["asset-types", id, "series"];
