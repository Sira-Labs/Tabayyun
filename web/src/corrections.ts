// Corrections on the series page (spec 037): the API's types and calls, the thirteen repair
// operations the form offers in plain words with their fields, the estimation presets of
// spec 057 with their substitution codes (spec 063), and the form's model. Pure functions,
// so the page and its tests share them.
import { ApiError, apiGet, apiSend } from "./api";
import type { Range } from "./seriesChart";
import type { Page } from "./types";

export type CorrectionStatus = "proposed" | "computed" | "failed" | "approved" | "rejected";

export const METHODS = [
  "mask",
  "clamp",
  "dedupe",
  "impute.linear",
  "impute.like_day",
  "impute.seasonal",
  "impute.kalman",
  "impute.clear_sky",
  "impute.power_curve",
  "impute.zero",
  "impute.previous_year",
  "align.resample",
  "transform.affine",
] as const;
export type Method = (typeof METHODS)[number];

export type CorrectionStats = { rows: number; changed: number; added: number; removed: number; unrepaired: number };
/** A run of touched samples; `from` and `to` are ns strings, half-open. */
export type CorrectionRange = { from: string; to: string; changed: number; added: number; removed: number };
export type Person = { id: string; name: string | null };
/** A stored correction's parameters; a precedence holds its `steps` list as nested values. */
export type Params = Record<string, unknown>;

/** The substitution of a correction proposed with an estimation preset (spec 057): the
 * preset and the codes of its steps that wrote samples, in precedence order. */
export type Substitution = { preset: string; codes: string[] };

/** One step of an estimation preset (spec 057): its method, parameters, code and citation. */
export type EstimationStep = { method: string; params: Params; code: string; source: string };

/** An estimation preset (`GET /api/corrections/presets`, spec 057): the order in which a
 * standard's methods are tried over a correction's window. */
export type EstimationPreset = { id: string; name: string; standard: string; summary: string; steps: EstimationStep[] };

/** A correction as the API returns it; `ranges` only from the single-correction route. */
export type Correction = {
  id: string;
  series_id: string;
  version: number;
  status: CorrectionStatus;
  method: string;
  params: Params;
  substitution: Substitution | null;
  window: { from: string; to: string };
  reason: string;
  finding_id: string | null;
  base_version: number | null;
  stats: CorrectionStats | null;
  error: string | null;
  proposed_by: Person | null;
  decided_by: Person | null;
  decision_note: string | null;
  created_at: string;
  computed_at: string | null;
  decided_at: string | null;
  ranges?: CorrectionRange[];
};

/** A curve of the preview: ns strings, `values` null where the line breaks. */
export type Curve = { ts: string[]; values: (number | null)[]; n_raw: number };

/** `POST /api/series/{id}/corrections/preview`. */
export type PreviewResponse = {
  window: { from: string; to: string };
  shown: { from: string; to: string };
  base_version: number | null;
  stats: CorrectionStats;
  /** The preset and the codes it used, for a preview of a preset (spec 057). */
  substitution?: Substitution | null;
  ranges: CorrectionRange[];
  before: Curve;
  after: Curve;
};

/** What a preview and a proposal share: a repair with its parameters, or an estimation
 * preset whose steps are tried in order (spec 057) — not both. */
export type OperationBody =
  | { method: Method; params: Params; from: string; to: string }
  | { preset: string; from: string; to: string };
export type ProposalBody = OperationBody & { reason: string; finding_id: string | null };

const id = encodeURIComponent;

export const correctionsApi = {
  /** The series' corrections, newest version first (the first 200). */
  list: (seriesId: string) => apiGet<Page<Correction>>(`/api/series/${id(seriesId)}/corrections?limit=200`),
  get: (correctionId: string) => apiGet<Correction>(`/api/corrections/${id(correctionId)}`),
  preview: (seriesId: string, body: OperationBody, width: number) =>
    apiSend<PreviewResponse>("POST", `/api/series/${id(seriesId)}/corrections/preview`, { ...body, width }),
  propose: (seriesId: string, body: ProposalBody) => apiSend<Correction>("POST", `/api/series/${id(seriesId)}/corrections`, body),
  /** The estimation presets with the substitution codes of their steps (spec 057). */
  presets: () => apiGet<{ items: EstimationPreset[] }>("/api/corrections/presets"),
  approve: (correctionId: string, note: string | null) =>
    apiSend<Correction>("POST", `/api/corrections/${id(correctionId)}/approve`, { note }),
  reject: (correctionId: string, note: string | null) =>
    apiSend<Correction>("POST", `/api/corrections/${id(correctionId)}/reject`, { note }),
};

/** Query keys; the list lives under the series' key, so reading the series again reads it too. */
export const correctionKeys = {
  list: (seriesId: string) => ["series", seriesId, "corrections"] as const,
  detail: (correctionId: string) => ["corrections", correctionId] as const,
  preview: (correctionId: string, width: number) => ["corrections", correctionId, "preview", width] as const,
  presets: () => ["corrections", "presets"] as const,
};

/** How often the list is read while a correction is being computed; tests shorten it. */
export const correctionPolling = { intervalMs: 2000 };

/** How often and how long the page looks for the corrected layer's score after an approval. */
export const rescorePolling = { intervalMs: 2000, timeoutMs: 60_000 };

/** An approval the page waits to see scored: its version and when it was decided. */
export type Awaited = { version: number; decidedAt: string | null; since: number };

/** Whether a corrected score includes an approval. The version alone does not say so: an
 * older version approved after a newer one is scored under the newer one's number, so the
 * score must also have been computed after the decision. */
export function scoreIncludes(score: { version: number | null; computed_at: string } | null | undefined, waiting: Awaited): boolean {
  if (!score || (score.version ?? 0) < waiting.version) return false;
  if (!waiting.decidedAt) return true;
  return isLater(score.computed_at, waiting.decidedAt);
}

/** An ISO timestamp as ms since the epoch and the ns within that ms: the API's timestamps
 * carry microseconds, which `Date.parse` drops. */
function instant(text: string): [number, number] {
  const fraction = /\.(\d+)/.exec(text)?.[1] ?? "";
  return [Date.parse(text), Number(fraction.slice(3, 9).padEnd(6, "0"))];
}

/** Whether timestamp `a` is strictly after `b`, to the precision they are written in. */
export function isLater(a: string, b: string): boolean {
  const [aMs, aNs] = instant(a);
  const [bMs, bNs] = instant(b);
  return aMs > bMs || (aMs === bMs && aNs > bNs);
}

// ---- durations ----

// Durations are counted in whole ns as BigInt, up to what the API takes (a signed 64-bit
// number), so that every stored duration is shown and sent back as it is: a correction
// proposed through the API may carry a gap below a second or beyond 2^53 ns (104 days).
const UNIT_NS = { d: 86_400_000_000_000n, h: 3_600_000_000_000n, m: 60_000_000_000n, s: 1_000_000_000n, ms: 1_000_000n, us: 1_000n, ns: 1n } as const;
const NS_PER_S = 1e9;
const UNITS = ["d", "h", "m", "s", "ms", "us", "ns"] as const;
const PIECE = /(\d+)\s*(ms|us|ns|s|m|h|d)/gy;
const MAX_DURATION_NS = 2n ** 63n - 1n;

/** A duration typed as `15m`, `1h`, `1d` or `1h 30m` in ns, as the digits the API takes;
 * null for anything else, for zero and for more than the API holds. */
export function parseDurationNs(text: string): string | null {
  const s = text.trim().toLowerCase();
  if (!s) return null;
  let total = 0n;
  let at = 0;
  while (at < s.length) {
    PIECE.lastIndex = at;
    const m = PIECE.exec(s);
    if (!m) return null;
    total += BigInt(m[1]!) * UNIT_NS[m[2] as keyof typeof UNIT_NS];
    at = PIECE.lastIndex;
    while (s[at] === " ") at++;
  }
  return total > 0n && total <= MAX_DURATION_NS ? total.toString() : null;
}

/** `parseDurationNs` as a number; null also beyond 2^53, where a number is no longer exact. */
export function parseDuration(text: string): number | null {
  const ns = parseDurationNs(text);
  return ns !== null && BigInt(ns) <= BigInt(Number.MAX_SAFE_INTEGER) ? Number(ns) : null;
}

/** A duration in ns as it is typed, exactly: `90m` reads `1h 30m`, 1500 ns `1us 500ns`.
 * Takes a number or the API's digits. Empty for what is no duration (zero, a fraction, a
 * number that is no longer exact, more than the API holds). */
export function durationText(ns: number | string): string {
  if (typeof ns === "number" ? !Number.isSafeInteger(ns) : !/^\d+$/.test(ns)) return "";
  let rest = BigInt(ns);
  if (rest <= 0n || rest > MAX_DURATION_NS) return "";
  const parts: string[] = [];
  for (const unit of UNITS) {
    const n = rest / UNIT_NS[unit];
    if (n > 0n) parts.push(`${n}${unit}`);
    rest -= n * UNIT_NS[unit];
  }
  return parts.join(" ");
}

// ---- the operations ----

/** The form's fields besides the window and the reason. */
export type OperationField =
  | "min"
  | "max"
  | "keep"
  | "maxGap"
  | "days"
  | "sameWeekday"
  | "period"
  | "periods"
  | "binWidth"
  | "minBin"
  | "years"
  | "grid"
  | "scale"
  | "offset";

export type Operation = {
  method: Method;
  /** The operation in plain words, as the select and the list show it. */
  label: string;
  /** One sentence on what it does to the samples of the window. */
  help: string;
  fields: readonly OperationField[];
};

export const OPERATIONS: readonly Operation[] = [
  { method: "mask", label: "Mask (mark as bad)", help: "Every sample of the window keeps its value and is marked bad.", fields: [] },
  {
    method: "clamp",
    label: "Clamp to limits",
    help: "Values below the minimum or above the maximum are set to it. Without either, the series' physical limits are used.",
    fields: ["min", "max"],
  },
  {
    method: "dedupe",
    label: "Remove duplicate timestamps",
    help: "Of several samples at one timestamp, one is kept.",
    fields: ["keep"],
  },
  {
    method: "impute.linear",
    label: "Fill gaps on a straight line",
    help: "Missing samples are estimated on the line between their neighbours.",
    fields: ["maxGap"],
  },
  {
    method: "impute.like_day",
    label: "Fill gaps like the same time on other days",
    help: "Missing samples are estimated from the same time of day on the days before and after.",
    fields: ["days", "sameWeekday"],
  },
  {
    method: "impute.seasonal",
    label: "Fill gaps with the series' rhythm",
    help: "Missing samples are estimated from the same point of the periods before and after, at the level the series has at the edges of the gap.",
    fields: ["period", "periods"],
  },
  {
    method: "impute.kalman",
    label: "Fill gaps with a smoothed level",
    help: "Missing samples between two measurements are estimated from a level smoothed over the samples around the gap. With a period, the series' rhythm is added.",
    fields: ["period", "periods", "maxGap"],
  },
  {
    method: "impute.clear_sky",
    label: "Fill gaps with the clear-sky curve (PV)",
    help: "Missing samples of a PV plant's power, or of an irradiance, follow the sun at the site: zero at night, by day the clear-sky curve at the level of the same time on the days before and after and of the rest of the day. The series needs a location.",
    fields: ["days"],
  },
  {
    method: "impute.power_curve",
    label: "Fill gaps from the wind speed (turbine)",
    help: "Missing samples of a turbine's power are estimated from the wind speed at it, on the turbine's own power curve. The series must be the power of a turbine group that has a wind speed.",
    fields: ["binWidth", "minBin"],
  },
  {
    method: "impute.zero",
    label: "Fill gaps with zero",
    help: "Missing samples and holes are set to zero.",
    fields: [],
  },
  {
    method: "impute.previous_year",
    label: "Fill gaps from the same date in earlier years",
    help: "Missing samples are estimated from the same time of day and date one to four years earlier.",
    fields: ["years"],
  },
  { method: "align.resample", label: "Resample to a grid", help: "The window gets one sample per step of the grid.", fields: ["grid"] },
  {
    method: "transform.affine",
    label: "Scale and shift",
    help: "Every value v becomes scale × v + offset.",
    fields: ["scale", "offset"],
  },
];

const BY_METHOD = new Map<string, Operation>(OPERATIONS.map((o) => [o.method, o]));

export function isMethod(value: string): value is Method {
  return BY_METHOD.has(value);
}

export function operationOf(method: Method): Operation {
  return BY_METHOD.get(method)!;
}

export const KEEP = ["first", "last", "mean"] as const;
export type Keep = (typeof KEEP)[number];
export const LIKE_DAY_DEFAULT_DAYS = 4;
export const LIKE_DAY_MAX_DAYS = 60;
/** `periods` of `impute.seasonal` and `impute.kalman` (spec 061). */
export const DEFAULT_PERIODS = 4;
export const MAX_PERIODS = 60;
/** `bin_width` (m/s) and `min_bin` of `impute.power_curve` (spec 066). */
export const POWER_CURVE_BIN_WIDTH = 0.5;
export const POWER_CURVE_MIN_BIN = 5;
/** The parameter in which the API says which wind-speed series a power curve was made
 * from (spec 066). The server sets it; it is never sent. */
export const WIND_SPEED_KEY = "wind_speed_series_id";
/** `years` of `impute.previous_year` (spec 057). */
export const PREVIOUS_YEAR_DEFAULT = 1;
export const PREVIOUS_YEAR_MAX = 4;
export const MAX_REASON = 2000;

// ---- the form ----

/** What the form edits: text fields stay text until they are sent. */
export type CorrectionForm = {
  method: Method;
  /** The estimation preset whose steps are used instead of the repair (spec 057); "" for a
   * repair of the form's own. */
  preset: string;
  /** The window as datetime-local text (local time, seconds). */
  from: string;
  to: string;
  /** The window as it was marked (drag, finding, visible range), exact to the ns; it holds
   * while the two texts still show it. */
  exact: Range | null;
  reason: string;
  findingId: string | null;
  min: string;
  max: string;
  keep: Keep;
  maxGap: string;
  days: string;
  sameWeekday: boolean;
  /** The rhythm's length as a duration. Empty is one day for `impute.seasonal` and no
   * rhythm for `impute.kalman`. */
  period: string;
  periods: string;
  /** The width of a wind-speed bin in m/s and the pairs a bin needs (`impute.power_curve`). */
  binWidth: string;
  minBin: string;
  years: string;
  grid: string;
  scale: string;
  offset: string;
};

export function emptyForm(): CorrectionForm {
  return {
    method: "impute.linear",
    preset: "",
    from: "",
    to: "",
    exact: null,
    reason: "",
    findingId: null,
    min: "",
    max: "",
    keep: "first",
    maxGap: "",
    days: String(LIKE_DAY_DEFAULT_DAYS),
    sameWeekday: false,
    period: "",
    periods: String(DEFAULT_PERIODS),
    binWidth: String(POWER_CURVE_BIN_WIDTH),
    minBin: String(POWER_CURVE_MIN_BIN),
    years: String(PREVIOUS_YEAR_DEFAULT),
    grid: "",
    scale: "1",
    offset: "0",
  };
}

const NS_PER_MS = 1e6;

/** A datetime-local value with seconds (local time) of an ns instant. */
export function localSeconds(ns: number): string {
  const d = new Date(ns / NS_PER_MS);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** The form with its window set to a marked range. */
export function withWindow(form: CorrectionForm, range: Range): CorrectionForm {
  const exact = { from: Math.round(range.from), to: Math.round(range.to) };
  return { ...form, exact, from: localSeconds(exact.from), to: localSeconds(exact.to) };
}

/** The form's window in ns: the marked one while the texts still show it, else the texts'.
 * Null when a bound is missing, malformed, or `to` is not after `from`. */
export function windowOf(form: Pick<CorrectionForm, "from" | "to" | "exact">): Range | null {
  if (form.exact && localSeconds(form.exact.from) === form.from && localSeconds(form.exact.to) === form.to) return form.exact;
  const from = Date.parse(form.from) * NS_PER_MS;
  const to = Date.parse(form.to) * NS_PER_MS;
  return Number.isFinite(from) && Number.isFinite(to) && to > from ? { from, to } : null;
}

/** Where the form shows a message. */
export type FormField = "window" | "reason" | "preset" | "method" | OperationField;
export type FormErrors = Partial<Record<FormField, string>>;

const number = (text: string): number | null => {
  const t = text.trim();
  if (!t) return null;
  const n = Number(t);
  return Number.isFinite(n) ? n : null;
};

const DURATION_HINT = "Type a duration such as 15m, 1h or 1d.";

/** What is wrong with the period and the number of periods. `impute.kalman` without a
 * period does not use the number, so it is not checked then. */
function periodErrors(form: CorrectionForm, out: FormErrors): void {
  const typed = form.period.trim() !== "";
  if (typed && parseDurationNs(form.period) === null) out.period = DURATION_HINT;
  if (form.method === "impute.kalman" && !typed) return;
  const periods = number(form.periods);
  if (periods === null || !Number.isInteger(periods) || periods < 1 || periods > MAX_PERIODS) out.periods = `Enter a whole number from 1 to ${MAX_PERIODS}.`;
}

/** `period_ns` and `periods` as the API takes them; without a period `impute.seasonal`
 * leaves the day to the API and `impute.kalman` sends neither. */
function periodParams(form: CorrectionForm): Params {
  const period = parseDurationNs(form.period);
  if (period !== null) return { period_ns: period, periods: Number(form.periods) };
  return form.method === "impute.seasonal" ? { periods: Number(form.periods) } : {};
}

/** What is wrong with the operation's fields and the window; empty when a preview can be
 * asked. A preset names the operation, so only the window is checked then. */
export function operationErrors(form: CorrectionForm): FormErrors {
  const out: FormErrors = {};
  if (!form.from || !form.to) out.window = "Mark a window on the chart or enter From and To.";
  else if (!windowOf(form)) out.window = "To must be later than From.";
  if (form.preset) return out;
  switch (form.method) {
    case "clamp": {
      const min = number(form.min);
      const max = number(form.max);
      if (form.min.trim() && min === null) out.min = "Enter a number, or leave it empty.";
      if (form.max.trim() && max === null) out.max = "Enter a number, or leave it empty.";
      if (min !== null && max !== null && min > max) out.max = "The maximum must not be below the minimum.";
      break;
    }
    case "impute.linear":
      if (form.maxGap.trim() && parseDurationNs(form.maxGap) === null) out.maxGap = DURATION_HINT;
      break;
    case "impute.like_day":
    case "impute.clear_sky": {
      const days = number(form.days);
      if (days === null || !Number.isInteger(days) || days < 1 || days > LIKE_DAY_MAX_DAYS) out.days = `Enter a whole number from 1 to ${LIKE_DAY_MAX_DAYS}.`;
      break;
    }
    case "impute.power_curve": {
      const width = number(form.binWidth);
      const pairs = number(form.minBin);
      if (width === null || width <= 0) out.binWidth = "Enter a number above 0.";
      if (pairs === null || !Number.isInteger(pairs) || pairs < 1) out.minBin = "Enter a whole number, 1 or more.";
      break;
    }
    case "impute.seasonal":
      periodErrors(form, out);
      break;
    case "impute.kalman":
      periodErrors(form, out);
      if (form.maxGap.trim() && parseDurationNs(form.maxGap) === null) out.maxGap = DURATION_HINT;
      break;
    case "impute.previous_year": {
      const years = number(form.years);
      if (years === null || !Number.isInteger(years) || years < 1 || years > PREVIOUS_YEAR_MAX) out.years = `Enter a whole number from 1 to ${PREVIOUS_YEAR_MAX}.`;
      break;
    }
    case "align.resample":
      if (parseDurationNs(form.grid) === null) out.grid = DURATION_HINT;
      break;
    case "transform.affine": {
      const scale = number(form.scale);
      if (scale === null) out.scale = "Enter a number.";
      else if (scale === 0) out.scale = "The scale must not be zero.";
      if (number(form.offset) === null) out.offset = "Enter a number.";
      break;
    }
    default:
      break;
  }
  return out;
}

/** What keeps the form from being proposed: the operation's errors and the reason's. */
export function formErrors(form: CorrectionForm): FormErrors {
  const out = operationErrors(form);
  const reason = form.reason.trim();
  if (!reason) out.reason = "Say why this correction is right.";
  else if (reason.length > MAX_REASON) out.reason = `At most ${MAX_REASON} characters.`;
  return out;
}

/** The operation's parameters as the API takes them: durations in ns as strings. */
export function paramsOf(form: CorrectionForm): Params {
  switch (form.method) {
    case "clamp": {
      const out: Params = {};
      const min = number(form.min);
      const max = number(form.max);
      if (min !== null) out.min = min;
      if (max !== null) out.max = max;
      return out;
    }
    case "dedupe":
      return { keep: form.keep };
    case "impute.linear": {
      const gap = parseDurationNs(form.maxGap);
      return gap === null ? {} : { max_gap_ns: gap };
    }
    case "impute.like_day":
      return { days: Number(form.days), same_weekday: form.sameWeekday };
    case "impute.seasonal":
      return periodParams(form);
    case "impute.kalman": {
      const gap = parseDurationNs(form.maxGap);
      return gap === null ? periodParams(form) : { ...periodParams(form), max_gap_ns: gap };
    }
    case "impute.clear_sky":
      return { days: Number(form.days) };
    case "impute.power_curve":
      return { bin_width: Number(form.binWidth), min_bin: Number(form.minBin) };
    case "impute.zero":
      return {};
    case "impute.previous_year":
      return { years: Number(form.years) };
    case "align.resample":
      return { grid_ns: parseDurationNs(form.grid) ?? "0" };
    case "transform.affine":
      return { scale: Number(form.scale), offset: Number(form.offset) };
    default:
      return {};
  }
}

/** The preview's body of a form without operation errors, else null. A preset names the
 * operation instead of a method and its parameters. */
export function operationBody(form: CorrectionForm): OperationBody | null {
  const window = windowOf(form);
  if (!window || Object.keys(operationErrors(form)).length > 0) return null;
  const { from, to } = { from: String(window.from), to: String(window.to) };
  if (form.preset) return { preset: form.preset, from, to };
  return { method: form.method, params: paramsOf(form), from, to };
}

/** The proposal of a valid form, else null. */
export function proposalBody(form: CorrectionForm): ProposalBody | null {
  const body = operationBody(form);
  if (!body || Object.keys(formErrors(form)).length > 0) return null;
  return { ...body, reason: form.reason.trim(), finding_id: form.findingId };
}

/** The form filled from a correction, to propose it again. A preset correction fills the
 * preset select (spec 063). */
export function formOfCorrection(
  c: Pick<Correction, "method" | "params" | "window" | "reason" | "finding_id"> & { substitution?: Substitution | null },
): CorrectionForm {
  const p = c.params;
  const text = (v: unknown, fallback: string) => (typeof v === "number" || typeof v === "string" ? String(v) : fallback);
  // The stored digits as they are: a number would round a duration beyond 2^53 ns.
  const duration = (v: unknown) => (typeof v === "string" || typeof v === "number" ? durationText(v) : "");
  const base = emptyForm();
  const form: CorrectionForm = {
    ...base,
    method: isMethod(c.method) ? c.method : base.method,
    preset: c.substitution?.preset ?? "",
    reason: c.reason,
    findingId: c.finding_id,
    min: text(p.min, ""),
    max: text(p.max, ""),
    keep: (KEEP as readonly unknown[]).includes(p.keep) ? (p.keep as Keep) : "first",
    maxGap: duration(p.max_gap_ns),
    days: text(p.days, base.days),
    sameWeekday: p.same_weekday === true,
    period: duration(p.period_ns),
    periods: text(p.periods, base.periods),
    binWidth: text(p.bin_width, base.binWidth),
    minBin: text(p.min_bin, base.minBin),
    years: text(p.years, base.years),
    grid: duration(p.grid_ns),
    scale: text(p.scale, base.scale),
    offset: text(p.offset, base.offset),
  };
  return withWindow(form, { from: Number(c.window.from), to: Number(c.window.to) });
}

/** The preview's body of a stored correction, or null for a method this page does not know.
 * A correction proposed with a preset previews with that preset (spec 063). The wind-speed
 * series the server recorded is left out: the API looks it up again and takes none. */
export function bodyOfCorrection(
  c: Pick<Correction, "method" | "params" | "window"> & { substitution?: Substitution | null },
): OperationBody | null {
  if (c.substitution?.preset) return { preset: c.substitution.preset, from: c.window.from, to: c.window.to };
  if (!isMethod(c.method)) return null;
  const params = Object.fromEntries(Object.entries(c.params).filter(([key]) => key !== WIND_SPEED_KEY));
  return { method: c.method, params, from: c.window.from, to: c.window.to };
}

// ---- words ----

const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

/** "12 samples added, 0 changed, 0 removed; 0 could not be estimated". */
export function countsSentence(stats: CorrectionStats): string {
  const n = (v: number) => v.toLocaleString("en-US");
  return `${plural(stats.added, "sample")} added, ${n(stats.changed)} changed, ${n(stats.removed)} removed; ${n(stats.unrepaired)} could not be estimated`;
}

/** A stored correction's repair in words, with the parameters that were set. */
export function operationWords(method: string, params: Params): string {
  if (!isMethod(method)) return method;
  const label = operationOf(method).label;
  const num = (v: unknown) => (typeof v === "number" ? v.toLocaleString("en-US", { maximumSignificantDigits: 6 }) : String(v));
  const has = (key: string) => params[key] !== undefined && params[key] !== null;
  const notes: string[] = [];
  switch (method) {
    case "clamp":
      if (has("min")) notes.push(`minimum ${num(params.min)}`);
      if (has("max")) notes.push(`maximum ${num(params.max)}`);
      if (notes.length === 0) notes.push("the series' physical limits");
      break;
    case "dedupe":
      notes.push(`keep the ${typeof params.keep === "string" ? params.keep : "first"}`);
      break;
    case "impute.linear":
      if (has("max_gap_ns")) notes.push(`gaps up to ${durationText(String(params.max_gap_ns)) || `${String(params.max_gap_ns)} ns`}`);
      break;
    case "impute.like_day": {
      const days = typeof params.days === "number" ? params.days : LIKE_DAY_DEFAULT_DAYS;
      notes.push(`${plural(days, "day")} before and after${params.same_weekday === true ? ", same weekday" : ""}`);
      break;
    }
    case "impute.seasonal":
    case "impute.kalman": {
      const periods = typeof params.periods === "number" ? params.periods : DEFAULT_PERIODS;
      const around = `${plural(periods, "period")} before and after`;
      if (has("period_ns")) notes.push(`period ${durationText(String(params.period_ns)) || `${String(params.period_ns)} ns`}, ${around}`);
      else if (method === "impute.seasonal") notes.push(`period 1d, ${around}`);
      if (has("max_gap_ns")) notes.push(`gaps up to ${durationText(String(params.max_gap_ns)) || `${String(params.max_gap_ns)} ns`}`);
      break;
    }
    case "impute.clear_sky": {
      const days = typeof params.days === "number" ? params.days : LIKE_DAY_DEFAULT_DAYS;
      notes.push(`${plural(days, "day")} before and after`);
      break;
    }
    case "impute.power_curve": {
      const width = typeof params.bin_width === "number" ? params.bin_width : POWER_CURVE_BIN_WIDTH;
      const pairs = typeof params.min_bin === "number" ? params.min_bin : POWER_CURVE_MIN_BIN;
      notes.push(`bins of ${num(width)} m/s with ${plural(pairs, "pair")} or more`);
      break;
    }
    case "impute.previous_year": {
      const years = typeof params.years === "number" ? params.years : PREVIOUS_YEAR_DEFAULT;
      notes.push(`${plural(years, "year")} back`);
      break;
    }
    case "align.resample":
      if (has("grid_ns")) notes.push(`every ${durationText(String(params.grid_ns)) || `${String(params.grid_ns)} ns`}`);
      break;
    case "transform.affine":
      notes.push(`× ${num(params.scale ?? 1)}, + ${num(params.offset ?? 0)}`);
      break;
    default:
      break;
  }
  return notes.length ? `${label} (${notes.join(", ")})` : label;
}

/** The name of a preset from the loaded list, else its id: a preset the list does not hold
 * (or a failed read) is still named. */
export function presetNameOf(id: string, presets: readonly Pick<EstimationPreset, "id" | "name">[]): string {
  return presets.find((p) => p.id === id)?.name ?? id;
}

/** A correction's substitution in words (spec 063): "AEMO preset, codes 17, 15", or "AEMO
 * preset" while no code is known (a correction still being computed); the id when the
 * preset's name is not known. */
export function substitutionWords(sub: Pick<Substitution, "preset" | "codes">, name?: string | null): string {
  const preset = name || sub.preset;
  return sub.codes.length ? `${preset} preset, codes ${sub.codes.join(", ")}` : `${preset} preset`;
}

export const STATUS_WORDS: Record<CorrectionStatus, string> = {
  proposed: "being computed",
  computed: "computed, waiting for a decision",
  failed: "failed",
  approved: "approved",
  rejected: "rejected",
};

// ---- errors ----

export const STALE_TEXT = "Another correction of this window was approved since this one was computed. Propose it again.";

const DECISION_TEXT: Record<string, string> = {
  stale: STALE_TEXT,
  not_computed: "This correction is no longer waiting for a decision.",
  already_decided: "This correction was already decided.",
  wind_speed_changed: "The turbine group no longer has the wind-speed series this correction was computed from. Reject it and propose it again.",
};

export function isStale(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409 && error.message === "stale";
}

/** What a refused approval or rejection means, or the API's text. */
export function decisionErrorText(error: unknown): string | null {
  if (!error) return null;
  if (error instanceof ApiError) {
    if (error.status === 403) return "Only editors of the workspace decide corrections.";
    return DECISION_TEXT[error.message] ?? error.message;
  }
  return error instanceof Error ? error.message : String(error);
}

export type CorrectionErrors = { fields: FormErrors; other: string | null };

// Which field a 422 line of the API is about, by the name it mentions; the first match wins.
const FIELD_HINTS: readonly [RegExp, FormField][] = [
  [/\bpreset\b/, "preset"],
  [/\breason\b/, "reason"],
  [/\bmax_gap_ns\b/, "maxGap"],
  [/\bgrid_ns\b/, "grid"],
  [/\bsame_weekday\b/, "sameWeekday"],
  [/\bperiod_ns\b/, "period"],
  [/\bperiods\b/, "periods"],
  [/\bbin_width\b/, "binWidth"],
  [/\bmin_bin\b/, "minBin"],
  [/\byears\b/, "years"],
  [/\bdays\b/, "days"],
  [/\bkeep\b|unknown variant .*`first`/, "keep"],
  [/\bscale\b/, "scale"],
  [/\boffset\b/, "offset"],
  [/\bclamp\b.*above max/, "max"],
  [/\bclamp\b/, "min"],
  [/^(from|to)\b|\bto must be later than from\b|\bwindow\b/, "window"],
];

const BODY_FIELDS: Record<string, FormField> = { from: "window", to: "window", reason: "reason", preset: "preset", method: "method", params: "method" };

type Item = { loc?: (string | number)[]; msg?: string; field?: string; message?: string };

/** The fields a form with a chosen preset renders: the window, the preset and the reason. */
const PRESET_FIELDS: readonly FormField[] = ["window", "reason", "preset"];

/** The API's answer to a refused preview or proposal, by the form's fields: a 422 with the
 * core's message goes to the field it names (to the repair when it names none), FastAPI's
 * list to the field of each item. With `preset` the form shows only the window, the preset
 * and the reason (the repair fields are hidden, spec 063): a message about a step — or one
 * that names no field — goes to the preset select instead of a field nobody renders. */
export function correctionErrors(error: unknown, opts: { preset?: boolean } = {}): CorrectionErrors {
  const out: CorrectionErrors = { fields: {}, other: null };
  if (!error) return out;
  if (!(error instanceof ApiError)) {
    out.other = error instanceof Error ? error.message : String(error);
    return out;
  }
  const home = (field: FormField): FormField => (opts.preset && !PRESET_FIELDS.includes(field) ? "preset" : field);
  const detail = (error.body as { detail?: unknown } | null)?.detail;
  if (error.status === 403) out.other = "Only editors of the workspace correct series.";
  else if (error.status === 503) out.other = "The data store cannot be read right now. Try again in a moment.";
  else if (error.status !== 422) out.other = error.message;
  else if (detail === "window_too_large") out.fields.window = "This window holds too many samples to correct at once. Choose a shorter one.";
  else if (detail === "finding_not_found") out.other = "The finding this correction was started from no longer exists. Clear it and propose again.";
  else if (typeof detail === "string") {
    const field = home(FIELD_HINTS.find(([re]) => re.test(detail))?.[1] ?? "method");
    out.fields[field] = out.fields[field] ? `${out.fields[field]}; ${detail}` : detail;
  } else if (Array.isArray(detail)) {
    const rest: string[] = [];
    for (const item of detail as Item[]) {
      const name = item.field ?? item.loc?.filter((p) => p !== "body")[0];
      const msg = item.message ?? item.msg ?? "invalid";
      const named = typeof name === "string" ? BODY_FIELDS[name] : undefined;
      const field = named ? home(named) : undefined;
      if (field) out.fields[field] = out.fields[field] ? `${out.fields[field]}; ${msg}` : msg;
      else rest.push(name === undefined ? msg : `${name}: ${msg}`);
    }
    if (rest.length) out.other = rest.join("; ");
  } else out.other = error.message;
  return out;
}

// ---- the preview's chart ----

type Column = (number | null | undefined)[];

/** A break (`null`) spreads over the x's next to it that the curve has no point at: uPlot
 * draws a gap between a null's neighbours in the joined x's, which are the other curve's. */
function spreadBreaks(column: Column): Column {
  const out = [...column];
  for (let i = 0; i < column.length; i++) {
    if (column[i] !== null) continue;
    for (let j = i - 1; j >= 0 && out[j] === undefined; j--) out[j] = null;
    for (let j = i + 1; j < out.length && out[j] === undefined; j++) out[j] = null;
  }
  return out;
}

/** uPlot's aligned data of a preview: x in seconds over both curves, then before and after.
 * A curve without a point at an x has `undefined` there, which its line passes through;
 * `null` is where it breaks. */
export function previewPlotData(preview: Pick<PreviewResponse, "before" | "after">): [number[], Column, Column] {
  const xs = [...new Set([...preview.before.ts, ...preview.after.ts].map(Number))].sort((a, b) => a - b);
  const column = (curve: Curve) => {
    const at = new Map(curve.ts.map((t, i) => [Number(t), curve.values[i] ?? null] as const));
    return spreadBreaks(xs.map((x) => (at.has(x) ? at.get(x)! : undefined)));
  };
  return [xs.map((x) => x / NS_PER_S), column(preview.before), column(preview.after)];
}
