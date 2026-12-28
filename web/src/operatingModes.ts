// Operating modes (spec 090): when a series' asset is idle or in maintenance. The definition
// lives in the series' metadata under `operating_modes`; the api segments a window into the
// modes, and the checks that judge values look at the running samples only.
import { apiGet, apiSend } from "./api";
import type { Finding, Series } from "./types";

export type ModeName = "running" | "idle" | "maintenance";

/** Idle at or below `below`, or at or above `above` (one of them), for `min_duration` or longer. */
export type IdleMode = { below?: number | null; above?: number | null; min_duration?: string };

/** One maintenance window; `from` and `to` are RFC 3339 instants. */
export type MaintenanceWindow = { from: string; to: string; note?: string | null };

export type OperatingModes = { idle?: IdleMode | null; maintenance?: MaintenanceWindow[] | null };

/** `GET /api/series/{id}/modes`: the modes of a window; ns as strings. */
export type ModesResponse = {
  defined: boolean;
  window: { from: string; to: string } | null;
  shares: Record<ModeName, number>;
  windows: { mode: "idle" | "maintenance"; from: string; to: string }[];
  truncated: boolean;
};

/** A profile's band as the baseline panel shows it. */
export type ModeBand = { mode: "whole" | "running" | "idle"; p001: number | null; median: number | null; p999: number | null };

export const METADATA_KEY = "operating_modes";
export const DEFAULT_MIN_DURATION = "10m";
export const MAX_WINDOWS = 200;
export const MAX_NOTE = 200;

const DURATION = /^([0-9.]+)\s*(s|min|m|h|d)$/;
const SECONDS: Record<string, number> = { s: 1, m: 60, min: 60, h: 3600, d: 86_400 };

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The definition in a series' metadata, or null when it defines no mode. What the api would
 * refuse is not judged here: the page shows what is stored. */
export function modesOf(metadata: Record<string, unknown> | undefined): OperatingModes | null {
  const stored = metadata?.[METADATA_KEY];
  if (!isObject(stored)) return null;
  const idle = isObject(stored.idle) ? (stored.idle as IdleMode) : null;
  const maintenance = Array.isArray(stored.maintenance) ? (stored.maintenance.filter(isObject) as MaintenanceWindow[]) : [];
  return idle || maintenance.length > 0 ? { idle, maintenance } : null;
}

/** The idle rule in words: "idle at or below 0.5 for 10m or longer". */
export function idleText(idle: IdleMode): string {
  const [side, value] = typeof idle.above === "number" ? ["above", idle.above] : ["below", idle.below];
  return `idle at or ${side} ${value ?? "?"} for ${idle.min_duration ?? DEFAULT_MIN_DURATION} or longer`;
}

/** What a form holds of one maintenance window: its bounds as `datetime-local` values. A
 * window that was stored keeps its stored instants while its bounds are not edited, so
 * seconds the input does not show are not lost. */
export type WindowDraft = { from: string; to: string; note: string; stored?: MaintenanceWindow };

export type ModesForm = { side: "none" | "below" | "above"; threshold: string; minDuration: string; windows: WindowDraft[] };

const pad = (n: number) => String(n).padStart(2, "0");

/** The `datetime-local` value (local time, minutes) of an instant; empty when it is none. */
export function localOf(instant: string): string {
  const d = new Date(instant);
  if (Number.isNaN(d.getTime())) return "";
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** The RFC 3339 instant of a `datetime-local` value, or null. */
export function instantOf(local: string): string | null {
  const d = new Date(local);
  return local && !Number.isNaN(d.getTime()) ? d.toISOString().replace(".000Z", "Z") : null;
}

export function formOfModes(modes: OperatingModes | null): ModesForm {
  const idle = modes?.idle ?? null;
  const side = !idle ? "none" : typeof idle.above === "number" ? "above" : "below";
  const threshold = side === "above" ? idle?.above : idle?.below;
  return {
    side,
    threshold: typeof threshold === "number" ? String(threshold) : "",
    minDuration: idle?.min_duration ?? DEFAULT_MIN_DURATION,
    windows: (modes?.maintenance ?? []).map((w) => ({ from: localOf(w.from), to: localOf(w.to), note: w.note ?? "", stored: w })),
  };
}

/** The seconds of a duration such as `10m`, or null. */
function seconds(text: string): number | null {
  const match = DURATION.exec(text.trim());
  const amount = match ? Number(match[1]) : NaN;
  return match && Number.isFinite(amount) ? amount * SECONDS[match[2]!]! : null;
}

/** The definition a form describes (null: no modes), or what is wrong with it, said as the
 * api would refuse it. */
export function modesOfForm(form: ModesForm): { modes: OperatingModes | null } | { error: string } {
  const out: OperatingModes = {};
  if (form.side !== "none") {
    const threshold = form.threshold.trim() === "" ? NaN : Number(form.threshold);
    if (!Number.isFinite(threshold)) return { error: "Give the idle threshold as a number." };
    const duration = seconds(form.minDuration);
    if (duration === null || duration < 30 || duration > 30 * 86_400) {
      return { error: "Give the minimum duration as 30s to 30d, such as 10m." };
    }
    out.idle = { [form.side]: threshold, min_duration: form.minDuration.trim() };
  }
  if (form.windows.length > MAX_WINDOWS) return { error: `A series can have at most ${MAX_WINDOWS} maintenance windows.` };
  const maintenance: MaintenanceWindow[] = [];
  for (const [i, w] of form.windows.entries()) {
    // Each bound on its own: the form shows minutes, so an untouched bound keeps its stored
    // seconds when only the other one was edited.
    const from = w.stored && localOf(w.stored.from) === w.from ? w.stored.from : instantOf(w.from);
    const to = w.stored && localOf(w.stored.to) === w.to ? w.stored.to : instantOf(w.to);
    if (!from || !to) return { error: `Maintenance window ${i + 1}: give both From and To.` };
    if (new Date(to).getTime() <= new Date(from).getTime()) return { error: `Maintenance window ${i + 1}: To must be later than From.` };
    const note = w.note.trim();
    if (note.length > MAX_NOTE) return { error: `Maintenance window ${i + 1}: the note can be at most ${MAX_NOTE} characters.` };
    maintenance.push(note ? { from, to, note } : { from, to });
  }
  if (maintenance.length > 0) out.maintenance = maintenance;
  return { modes: out.idle || out.maintenance ? out : null };
}

/** The mode a finding lies in, when its run segmented the series (`evidence.mode`). */
export function modeOfFinding(finding: Pick<Finding, "evidence">): ModeName | null {
  const mode = finding.evidence?.mode;
  return mode === "running" || mode === "idle" || mode === "maintenance" ? mode : null;
}

/** A mode as it reads after a finding: "while running", "while idle", "in maintenance". */
export function modeWords(mode: ModeName): string {
  return mode === "maintenance" ? "in maintenance" : `while ${mode}`;
}

const numberOrNull = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

/** The band (p0.1, median, p99.9) of a baseline's whole profile and of its running and idle
 * profiles, or null for a baseline without profiles per mode. */
export function modeBands(profile: Record<string, unknown>): ModeBand[] | null {
  const byMode = profile.by_mode;
  if (!isObject(byMode) || !isObject(byMode.running)) return null;
  const band = (mode: ModeBand["mode"], p: Record<string, unknown>): ModeBand => ({
    mode,
    p001: numberOrNull(p.p001),
    median: numberOrNull(p.median),
    p999: numberOrNull(p.p999),
  });
  const bands = [band("whole", profile), band("running", byMode.running)];
  // An idle profile without a sample has no band to show.
  if (isObject(byMode.idle) && numberOrNull(byMode.idle.median) !== null) bands.push(band("idle", byMode.idle));
  return bands;
}

const seriesPath = (seriesId: string) => `/api/series/${encodeURIComponent(seriesId)}`;

export const modesApi = {
  /** The modes of a window (ns), or of the chart's default window. */
  get: (seriesId: string, range: { from: number; to: number } | null) => {
    const query = range ? `?${new URLSearchParams({ from: String(Math.round(range.from)), to: String(Math.round(range.to)) })}` : "";
    return apiGet<ModesResponse>(`${seriesPath(seriesId)}/modes${query}`);
  },
  /** Store a series' definition (null: none). A PATCH replaces the whole metadata object, so
   * the series is read first and its other keys are sent back as they are now. */
  save: async (seriesId: string, modes: OperatingModes | null): Promise<Series> => {
    const current = await apiGet<Series>(seriesPath(seriesId));
    const metadata: Record<string, unknown> = { ...(current.metadata ?? {}) };
    if (modes) metadata[METADATA_KEY] = modes;
    else delete metadata[METADATA_KEY];
    return apiSend<Series>("PATCH", seriesPath(seriesId), { metadata });
  },
};
