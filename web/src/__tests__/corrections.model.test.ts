import { describe, expect, it } from "vitest";
import { ApiError } from "../api";
import {
  METHODS,
  OPERATIONS,
  STALE_TEXT,
  bodyOfCorrection,
  correctionErrors,
  presetNameOf,
  substitutionWords,
  countsSentence,
  decisionErrorText,
  durationText,
  scoreIncludes,
  emptyForm,
  formErrors,
  formOfCorrection,
  isStale,
  localSeconds,
  operationBody,
  operationErrors,
  operationOf,
  operationWords,
  paramsOf,
  parseDuration,
  parseDurationNs,
  previewPlotData,
  proposalBody,
  windowOf,
  withWindow,
  type CorrectionForm,
} from "../corrections";

const H = 3600e9;
const T0 = 1_767_225_600_000_000_000;
const WINDOW = { from: T0, to: T0 + 3 * H };

const form = (patch: Partial<CorrectionForm> = {}): CorrectionForm => ({ ...withWindow(emptyForm(), WINDOW), reason: "modem down", ...patch });
const apiError = (status: number, detail: unknown) => new ApiError(status, typeof detail === "string" ? detail : "invalid", { detail });

describe("corrections.model: operations", () => {
  it("offers the thirteen operations in plain words", () => {
    expect(OPERATIONS.map((o) => o.method)).toEqual([...METHODS]);
    expect(OPERATIONS.map((o) => o.label)).toEqual([
      "Mask (mark as bad)",
      "Clamp to limits",
      "Remove duplicate timestamps",
      "Fill gaps on a straight line",
      "Fill gaps like the same time on other days",
      "Fill gaps with the series' rhythm",
      "Fill gaps with a smoothed level",
      "Fill gaps with the clear-sky curve (PV)",
      "Fill gaps from the wind speed (turbine)",
      "Fill gaps with zero",
      "Fill gaps from the same date in earlier years",
      "Resample to a grid",
      "Scale and shift",
    ]);
    expect(OPERATIONS.every((o) => o.help.length > 0)).toBe(true);
  });

  it("names the fields of each operation", () => {
    expect(Object.fromEntries(OPERATIONS.map((o) => [o.method, o.fields]))).toEqual({
      mask: [],
      clamp: ["min", "max"],
      dedupe: ["keep"],
      "impute.linear": ["maxGap"],
      "impute.like_day": ["days", "sameWeekday"],
      "impute.seasonal": ["period", "periods"],
      "impute.kalman": ["period", "periods", "maxGap"],
      "impute.clear_sky": ["days"],
      "impute.power_curve": ["binWidth", "minBin"],
      "impute.zero": [],
      "impute.previous_year": ["years"],
      "align.resample": ["grid"],
      "transform.affine": ["scale", "offset"],
    });
    expect(operationOf("clamp").label).toBe("Clamp to limits");
  });

  it("sends each operation's parameters as the API takes them", () => {
    expect(paramsOf(form({ method: "mask" }))).toEqual({});
    expect(paramsOf(form({ method: "clamp", min: "0", max: " 150.5 " }))).toEqual({ min: 0, max: 150.5 });
    expect(paramsOf(form({ method: "clamp", max: "150" }))).toEqual({ max: 150 });
    expect(paramsOf(form({ method: "clamp" }))).toEqual({});
    expect(paramsOf(form({ method: "dedupe", keep: "mean" }))).toEqual({ keep: "mean" });
    expect(paramsOf(form({ method: "impute.linear" }))).toEqual({});
    expect(paramsOf(form({ method: "impute.linear", maxGap: "6h" }))).toEqual({ max_gap_ns: String(6 * H) });
    expect(paramsOf(form({ method: "impute.like_day", days: "7", sameWeekday: true }))).toEqual({ days: 7, same_weekday: true });
    // Spec 061. Without a period the seasonal fill leaves the day to the API, and the smoother has no rhythm.
    expect(paramsOf(form({ method: "impute.seasonal" }))).toEqual({ periods: 4 });
    expect(paramsOf(form({ method: "impute.seasonal", period: "7d", periods: "2" }))).toEqual({ period_ns: String(7 * 24 * H), periods: 2 });
    expect(paramsOf(form({ method: "impute.kalman" }))).toEqual({});
    expect(paramsOf(form({ method: "impute.kalman", periods: "9", maxGap: "6h" }))).toEqual({ max_gap_ns: String(6 * H) });
    expect(paramsOf(form({ method: "impute.kalman", period: "1d", maxGap: "6h" }))).toEqual({ period_ns: String(24 * H), periods: 4, max_gap_ns: String(6 * H) });
    expect(paramsOf(form({ method: "align.resample", grid: "15m" }))).toEqual({ grid_ns: "900000000000" });
    expect(paramsOf(form({ method: "transform.affine", scale: "0.001", offset: "-2" }))).toEqual({ scale: 0.001, offset: -2 });
  });

  it("says a stored correction's repair in words", () => {
    expect(operationWords("mask", {})).toBe("Mask (mark as bad)");
    expect(operationWords("clamp", { min: 0, max: 200 })).toBe("Clamp to limits (minimum 0, maximum 200)");
    expect(operationWords("clamp", {})).toBe("Clamp to limits (the series' physical limits)");
    expect(operationWords("dedupe", { keep: "last" })).toBe("Remove duplicate timestamps (keep the last)");
    expect(operationWords("impute.linear", {})).toBe("Fill gaps on a straight line");
    expect(operationWords("impute.linear", { max_gap_ns: String(6 * H) })).toBe("Fill gaps on a straight line (gaps up to 6h)");
    expect(operationWords("impute.like_day", { days: 1, same_weekday: true })).toBe(
      "Fill gaps like the same time on other days (1 day before and after, same weekday)",
    );
    expect(operationWords("impute.seasonal", {})).toBe("Fill gaps with the series' rhythm (period 1d, 4 periods before and after)");
    expect(operationWords("impute.seasonal", { period_ns: String(7 * 24 * H), periods: 1 })).toBe("Fill gaps with the series' rhythm (period 7d, 1 period before and after)");
    expect(operationWords("impute.kalman", {})).toBe("Fill gaps with a smoothed level");
    expect(operationWords("impute.kalman", { period_ns: String(24 * H), periods: 2, max_gap_ns: String(6 * H) })).toBe(
      "Fill gaps with a smoothed level (period 1d, 2 periods before and after, gaps up to 6h)",
    );
    expect(operationWords("impute.kalman", { periods: 4, max_gap_ns: String(6 * H) })).toBe("Fill gaps with a smoothed level (gaps up to 6h)");
    expect(operationWords("align.resample", { grid_ns: "900000000000" })).toBe("Resample to a grid (every 15m)");
    expect(operationWords("transform.affine", { scale: 2, offset: 0.5 })).toBe("Scale and shift (× 2, + 0.5)");
    expect(operationWords("smooth", {})).toBe("smooth");
  });
});

describe("corrections.model: durations", () => {
  it("reads 15m, 1h and 1d, and sums of them", () => {
    expect(parseDuration("15m")).toBe(15 * 60e9);
    expect(parseDuration("1h")).toBe(H);
    expect(parseDuration("1d")).toBe(24 * H);
    expect(parseDuration(" 90S ")).toBe(90e9);
    expect(parseDuration("1h 30m")).toBe(1.5 * H);
    expect(parseDuration("1h30m")).toBe(1.5 * H);
  });

  it("refuses anything else", () => {
    for (const text of ["", "  ", "15", "m", "1.5h", "-1h", "1w", "1h and", "0m", "15 minutes", "1e3s"]) expect(parseDuration(text), text).toBeNull();
    expect(parseDuration("999999999d")).toBeNull();
  });

  it("writes a duration as it is typed", () => {
    expect(durationText(15 * 60e9)).toBe("15m");
    expect(durationText(1.5 * H)).toBe("1h 30m");
    expect(durationText(24 * H)).toBe("1d");
    expect(durationText(25 * H + 5e9)).toBe("1d 1h 5s");
    // Below a second too, so that a stored gap or grid is shown and sent back as it is.
    expect(durationText(1500)).toBe("1us 500ns");
    expect(durationText(250e6)).toBe("250ms");
    expect(parseDuration("250ms")).toBe(250e6);
    expect(parseDuration(durationText(1e9 + 1))).toBe(1e9 + 1);
    // Beyond 2^53 ns too: the digits go through as they are, up to what the API holds.
    const long = formOfCorrection({ method: "impute.linear", params: { max_gap_ns: "9007199254740993" }, window: { from: "0", to: "1000" }, reason: "r", finding_id: null });
    expect(long.maxGap).toBe("104d 5h 59m 59s 254ms 740us 993ns");
    expect(paramsOf(long)).toEqual({ max_gap_ns: "9007199254740993" });
    expect(parseDurationNs("106751d")).toBe("9223286400000000000");
    expect(parseDurationNs("106752d")).toBeNull();
    expect(durationText("9223372036854775808")).toBe("");
    expect(durationText(0)).toBe("");
    expect(durationText(1.5)).toBe("");
    expect(formOfCorrection({ method: "impute.linear", params: { max_gap_ns: "500000000" }, window: { from: "0", to: "1000" }, reason: "r", finding_id: null }).maxGap).toBe("500ms");
    for (const text of ["15m", "1h 30m", "2d", "45s"]) expect(durationText(parseDuration(text)!)).toBe(text);
  });
});

describe("corrections.model: validation", () => {
  it("needs a window and a reason", () => {
    expect(formErrors(emptyForm())).toEqual({ window: "Mark a window on the chart or enter From and To.", reason: "Say why this correction is right." });
    expect(operationErrors(form({ reason: "" }))).toEqual({});
    expect(formErrors(form())).toEqual({});
    expect(formErrors(form({ reason: "x".repeat(2001) })).reason).toBe("At most 2000 characters.");
    expect(formErrors(form({ reason: ` ${"x".repeat(2000)} ` }))).toEqual({});
    expect(formErrors(form({ from: "2026-01-02T00:00", to: "2026-01-01T00:00" })).window).toBe("To must be later than From.");
  });

  it("checks the fields of the chosen operation only", () => {
    const bad = { min: "low", max: "x", maxGap: "soon", days: "0", grid: "", scale: "0", offset: "" };
    expect(operationErrors(form({ method: "mask", ...bad }))).toEqual({});
    expect(operationErrors(form({ method: "dedupe", ...bad }))).toEqual({});
    expect(Object.keys(operationErrors(form({ method: "clamp", ...bad })))).toEqual(["min", "max"]);
    expect(operationErrors(form({ method: "clamp", min: "5", max: "1" }))).toEqual({ max: "The maximum must not be below the minimum." });
    expect(operationErrors(form({ method: "clamp" }))).toEqual({});
    expect(Object.keys(operationErrors(form({ method: "impute.linear", ...bad })))).toEqual(["maxGap"]);
    expect(Object.keys(operationErrors(form({ method: "impute.like_day", ...bad })))).toEqual(["days"]);
    for (const days of ["1.5", "61", "many", ""]) expect(operationErrors(form({ method: "impute.like_day", days })).days, days).toBeTruthy();
    expect(operationErrors(form({ method: "impute.like_day", days: "60" }))).toEqual({});
    // Spec 061: the period is a duration or empty; the number of periods counts where a period is used.
    const off = { ...bad, period: "daily", periods: "0" };
    expect(operationErrors(form({ method: "impute.seasonal", ...off }))).toEqual({ period: "Type a duration such as 15m, 1h or 1d.", periods: "Enter a whole number from 1 to 60." });
    expect(Object.keys(operationErrors(form({ method: "impute.kalman", ...off })))).toEqual(["period", "periods", "maxGap"]);
    expect(Object.keys(operationErrors(form({ method: "impute.kalman", ...off, period: "" })))).toEqual(["maxGap"]);
    expect(Object.keys(operationErrors(form({ method: "impute.seasonal", ...off, period: "" })))).toEqual(["periods"]);
    for (const periods of ["1.5", "61", "many", ""]) expect(operationErrors(form({ method: "impute.seasonal", periods })).periods, periods).toBeTruthy();
    expect(operationErrors(form({ method: "impute.seasonal", period: "1d", periods: "60" }))).toEqual({});
    expect(operationErrors(form({ method: "impute.kalman", period: "1d", periods: "1", maxGap: "6h" }))).toEqual({});
    expect(operationErrors(form({ method: "impute.kalman" }))).toEqual({});
    expect(operationErrors(form({ method: "align.resample", ...bad }))).toEqual({ grid: "Type a duration such as 15m, 1h or 1d." });
    expect(operationErrors(form({ method: "transform.affine", ...bad }))).toEqual({ scale: "The scale must not be zero.", offset: "Enter a number." });
  });

  it("builds the bodies of a valid form only", () => {
    const ok = form({ method: "impute.linear", maxGap: "6h" });
    const op = { method: "impute.linear", params: { max_gap_ns: String(6 * H) }, from: String(T0), to: String(T0 + 3 * H) };
    expect(operationBody(ok)).toEqual(op);
    expect(proposalBody({ ...ok, reason: "  modem down  ", findingId: "f1" })).toEqual({ ...op, reason: "modem down", finding_id: "f1" });
    // A preview needs no reason; a proposal does.
    expect(operationBody({ ...ok, reason: "" })).toEqual(op);
    expect(proposalBody({ ...ok, reason: "" })).toBeNull();
    expect(operationBody({ ...ok, maxGap: "soon" })).toBeNull();
    const window = { from: String(T0), to: String(T0 + 3 * H) };
    expect(operationBody(form({ method: "impute.seasonal", period: "1d", periods: "3" }))).toEqual({
      method: "impute.seasonal",
      params: { period_ns: String(24 * H), periods: 3 },
      ...window,
    });
    expect(proposalBody(form({ method: "impute.kalman", period: "1d", maxGap: "6h" }))).toEqual({
      method: "impute.kalman",
      params: { period_ns: String(24 * H), periods: 4, max_gap_ns: String(6 * H) },
      ...window,
      reason: "modem down",
      finding_id: null,
    });
    expect(operationBody(form({ method: "impute.seasonal", periods: "0" }))).toBeNull();
    expect(operationBody(form({ method: "impute.kalman", period: "daily" }))).toBeNull();
    expect(proposalBody({ ...ok, to: "" })).toBeNull();
  });

  it("keeps a marked window to the nanosecond until it is typed over", () => {
    // Numbers keep ns of these years to 256 ns (see `Range`).
    const exact = { from: T0 + 1_234_432, to: T0 + H + 512 };
    const marked = withWindow(emptyForm(), exact);
    expect(marked.from).toBe(localSeconds(exact.from));
    expect(windowOf(marked)).toEqual(exact);
    expect(localSeconds(T0)).toMatch(/^2026-01-01T\d\d:\d\d:00$/);
    const typed = { ...marked, to: localSeconds(T0 + 2 * H).slice(0, 16) };
    expect(windowOf(typed)).toEqual({ from: T0, to: T0 + 2 * H });
    expect(windowOf({ ...marked, to: "" })).toBeNull();
    expect(windowOf({ ...marked, to: marked.from })).toBeNull();
  });

  it("fills the form from a correction, to propose it again", () => {
    const c = {
      method: "align.resample",
      params: { grid_ns: "900000000000" },
      window: { from: String(T0 + 1024), to: String(T0 + H) },
      reason: "meter clock",
      finding_id: "f1",
    };
    const again = formOfCorrection(c);
    expect(again).toMatchObject({ method: "align.resample", grid: "15m", reason: "meter clock", findingId: "f1" });
    expect(proposalBody(again)).toEqual({
      method: c.method,
      params: c.params,
      from: c.window.from,
      to: c.window.to,
      reason: "meter clock",
      finding_id: "f1",
    });
    expect(bodyOfCorrection(c)).toEqual({ method: c.method, params: c.params, from: c.window.from, to: c.window.to });
    expect(bodyOfCorrection({ ...c, method: "smooth" })).toBeNull();
    const filled = formOfCorrection({ ...c, method: "impute.like_day", params: { days: 2, same_weekday: true } });
    expect(paramsOf(filled)).toEqual({ days: 2, same_weekday: true });
    const rhythm = formOfCorrection({ ...c, method: "impute.seasonal", params: { period_ns: String(7 * 24 * H), periods: 2 } });
    expect(rhythm).toMatchObject({ method: "impute.seasonal", period: "7d", periods: "2" });
    expect(paramsOf(rhythm)).toEqual({ period_ns: String(7 * 24 * H), periods: 2 });
    const smoothed = formOfCorrection({ ...c, method: "impute.kalman", params: { period_ns: String(24 * H), periods: 3, max_gap_ns: String(6 * H) } });
    expect(paramsOf(smoothed)).toEqual({ period_ns: String(24 * H), periods: 3, max_gap_ns: String(6 * H) });
    expect(paramsOf(formOfCorrection({ ...c, method: "impute.kalman", params: {} }))).toEqual({});
    expect(paramsOf(formOfCorrection({ ...c, method: "impute.seasonal", params: {} }))).toEqual({ periods: 4 });
    const scaled = formOfCorrection({ ...c, method: "transform.affine", params: { scale: 0.5, offset: 3 } });
    expect(paramsOf(scaled)).toEqual({ scale: 0.5, offset: 3 });
    expect(paramsOf(formOfCorrection({ ...c, method: "clamp", params: { max: 9 } }))).toEqual({ max: 9 });
  });
});

describe("corrections.model: words and errors", () => {
  it("says the counts in a sentence", () => {
    expect(countsSentence({ rows: 96, changed: 0, added: 12, removed: 0, unrepaired: 0 })).toBe(
      "12 samples added, 0 changed, 0 removed; 0 could not be estimated",
    );
    expect(countsSentence({ rows: 5000, changed: 1200, added: 1, removed: 3, unrepaired: 2 })).toBe(
      "1 sample added, 1,200 changed, 3 removed; 2 could not be estimated",
    );
  });

  it("puts the API's 422 at the field it names", () => {
    const at = (detail: unknown) => correctionErrors(apiError(422, detail)).fields;
    expect(at("impute.linear: max_gap_ns must be positive")).toEqual({ maxGap: "impute.linear: max_gap_ns must be positive" });
    expect(at("align.resample: grid_ns must be positive")).toHaveProperty("grid");
    expect(at("impute.like_day: days must be 1 to 60")).toHaveProperty("days");
    expect(at("impute.seasonal: periods must be 1 to 60")).toEqual({ periods: "impute.seasonal: periods must be 1 to 60" });
    expect(at("impute.seasonal: period_ns must be at least two sampling intervals")).toHaveProperty("period");
    expect(at("impute.kalman: period_ns must be positive")).toHaveProperty("period");
    expect(at("impute.kalman: max_gap_ns must be positive")).toHaveProperty("maxGap");
    expect(at("impute.kalman needs the series' sampling interval")).toHaveProperty("method");
    expect(at("clamp needs min or max, or a series with physical limits")).toHaveProperty("min");
    expect(at("clamp: min must not be above max")).toHaveProperty("max");
    expect(at("transform.affine: scale and offset must be finite and scale not zero")).toHaveProperty("scale");
    expect(at("unknown variant `middle`, expected one of `first`, `last`, `mean`")).toHaveProperty("keep");
    expect(at("to must be later than from")).toHaveProperty("window");
    expect(at("from must be nanoseconds as an integer or a decimal string")).toHaveProperty("window");
    expect(at("reason must have 1 to 2000 characters")).toHaveProperty("reason");
    expect(at("impute.like_day needs the series' sampling interval")).toEqual({ method: "impute.like_day needs the series' sampling interval" });
    expect(at("window_too_large").window).toMatch(/too many samples/);
    expect(at([{ loc: ["body", "reason"], msg: "Field required" }])).toEqual({ reason: "Field required" });
    expect(correctionErrors(apiError(422, [{ loc: ["body", "surprise"], msg: "Extra inputs" }]))).toEqual({ fields: {}, other: "surprise: Extra inputs" });
  });

  it("puts a preset's step error at the preset select, not on the hidden repair", () => {
    const at = (detail: unknown) => correctionErrors(apiError(422, detail), { preset: true }).fields;
    expect(at("impute.like_day needs the series' sampling interval")).toEqual({
      preset: "impute.like_day needs the series' sampling interval",
    });
    expect(at("impute.like_day: days must be 1 to 60")).toHaveProperty("preset");
    expect(at("reason must have 1 to 2000 characters")).toHaveProperty("reason");
    expect(at("to must be later than from")).toHaveProperty("window");
    expect(at([{ loc: ["body", "params"], msg: "Field required" }])).toHaveProperty("preset");
    expect(at([{ loc: ["body", "preset"], msg: "Unknown preset" }])).toEqual({ preset: "Unknown preset" });
  });

  it("says what other refusals mean", () => {
    expect(correctionErrors(null)).toEqual({ fields: {}, other: null });
    expect(correctionErrors(apiError(422, "finding_not_found")).other).toMatch(/no longer exists/);
    expect(correctionErrors(apiError(403, "forbidden")).other).toBe("Only editors of the workspace correct series.");
    expect(correctionErrors(apiError(503, "cache_unavailable")).other).toMatch(/cannot be read right now/);
    expect(correctionErrors(apiError(500, "boom")).other).toBe("boom");
    expect(correctionErrors(new Error("offline")).other).toBe("offline");
    expect(isStale(apiError(409, "stale"))).toBe(true);
    expect(isStale(apiError(409, "not_computed"))).toBe(false);
    expect(decisionErrorText(apiError(409, "stale"))).toBe(STALE_TEXT);
    expect(decisionErrorText(apiError(409, "already_decided"))).toBe("This correction was already decided.");
    expect(decisionErrorText(apiError(409, "not_computed"))).toBe("This correction is no longer waiting for a decision.");
    // Spec 066: a power curve built from a wind speed the group no longer has.
    expect(decisionErrorText(apiError(409, "wind_speed_changed"))).toMatch(/no longer has the wind-speed series/);
    expect(isStale(apiError(409, "wind_speed_changed"))).toBe(false);
    expect(decisionErrorText(apiError(500, "boom"))).toBe("boom");
    expect(decisionErrorText(null)).toBeNull();
  });

  it("joins the two curves of a preview on time", () => {
    const data = previewPlotData({
      before: { ts: [String(T0), String(T0 + H), String(T0 + 4 * H), String(T0 + 6 * H)], values: [1, null, 5, 7], n_raw: 3 },
      after: { ts: [String(T0), String(T0 + 2 * H), String(T0 + 3 * H), String(T0 + 4 * H), String(T0 + 5 * H)], values: [1, 3, 4, 5, 6], n_raw: 5 },
    });
    const s = T0 / 1e9;
    expect(data).toEqual([
      [s, s + 3600, s + 7200, s + 10800, s + 14400, s + 18000, s + 21600],
      // A break covers the x's the curve has no point at; elsewhere its line passes through them.
      [1, null, null, null, 5, undefined, 7],
      [1, undefined, 3, 4, 5, 6, undefined],
    ]);
  });
});

describe("corrections.model: estimation (spec 063)", () => {
  const at = (detail: string) => correctionErrors(apiError(422, detail)).fields;
  const WINDOW = { from: String(T0), to: String(T0 + 3 * H) };

  it("sends impute.zero and impute.previous_year and says them in words", () => {
    expect(paramsOf(form({ method: "impute.zero" }))).toEqual({});
    expect(paramsOf(form({ method: "impute.previous_year" }))).toEqual({ years: 1 });
    expect(paramsOf(form({ method: "impute.previous_year", years: " 3 " }))).toEqual({ years: 3 });
    expect(operationWords("impute.zero", {})).toBe("Fill gaps with zero");
    expect(operationWords("impute.previous_year", {})).toBe("Fill gaps from the same date in earlier years (1 year back)");
    expect(operationWords("impute.previous_year", { years: 2 })).toBe("Fill gaps from the same date in earlier years (2 years back)");
    for (const years of ["0", "5", "1.5", "many", ""]) {
      expect(operationErrors(form({ method: "impute.previous_year", years })).years, years).toBe("Enter a whole number from 1 to 4.");
    }
    expect(operationErrors(form({ method: "impute.previous_year", years: "4" }))).toEqual({});
    expect(operationErrors(form({ method: "impute.zero", years: "many" }))).toEqual({});
  });

  it("sends a preset instead of a method and checks only the window then", () => {
    const preset = form({ preset: "aemo", method: "clamp", min: "low" });
    expect(operationErrors(preset)).toEqual({});
    expect(operationBody(preset)).toEqual({ preset: "aemo", ...WINDOW });
    expect(proposalBody(preset)).toEqual({ preset: "aemo", ...WINDOW, reason: "modem down", finding_id: null });
    expect(operationBody({ ...preset, to: "" })).toBeNull();
    expect(operationBody({ ...preset, preset: "", method: "clamp", min: "low" })).toBeNull();
    expect(operationBody(form({ method: "impute.linear" }))).toEqual({ method: "impute.linear", params: {}, ...WINDOW });
  });

  it("fills the form from a preset correction and previews it with its preset", () => {
    const c = {
      method: "impute.precedence",
      params: { steps: [{ method: "impute.linear", max_gap_ns: String(2 * H) }] },
      substitution: { preset: "aemo", codes: ["17"] },
      window: { from: String(T0), to: String(T0 + H) },
      reason: "AEMO substitution",
      finding_id: "f1",
    };
    const again = formOfCorrection(c);
    expect(again).toMatchObject({ preset: "aemo", reason: "AEMO substitution", findingId: "f1" });
    expect(proposalBody(again)).toEqual({ preset: "aemo", from: c.window.from, to: c.window.to, reason: "AEMO substitution", finding_id: "f1" });
    expect(bodyOfCorrection(c)).toEqual({ preset: "aemo", from: c.window.from, to: c.window.to });
    // A precedence without a preset (a correction proposed by hand) is no form operation.
    expect(bodyOfCorrection({ ...c, substitution: null })).toBeNull();
    expect(formOfCorrection({ ...c, substitution: null })).toMatchObject({ preset: "" });
  });

  it("says a substitution and names its preset", () => {
    const presets = [{ id: "aemo", name: "AEMO" }, { id: "ubp", name: "UBP" }];
    expect(substitutionWords({ preset: "aemo", codes: ["17", "15"] }, presetNameOf("aemo", presets))).toBe("AEMO preset, codes 17, 15");
    expect(substitutionWords({ preset: "aemo", codes: [] }, presetNameOf("aemo", presets))).toBe("AEMO preset");
    expect(substitutionWords({ preset: "gone", codes: ["17"] }, presetNameOf("gone", presets))).toBe("gone preset, codes 17");
    expect(substitutionWords({ preset: "aemo", codes: ["17"] })).toBe("aemo preset, codes 17");
    expect(presetNameOf("aemo", [])).toBe("aemo");
  });

  it("puts a 422 that names the preset or the years at its field", () => {
    expect(at("unknown preset; known presets: ubp, aemo")).toEqual({ preset: "unknown preset; known presets: ubp, aemo" });
    expect(at("give a preset or a method, not both")).toEqual({ preset: "give a preset or a method, not both" });
    expect(at("impute.previous_year: years must be 1 to 4")).toEqual({ years: "impute.previous_year: years must be 1 to 4" });
  });
});

describe("corrections.model: physics-aware imputation (spec 066)", () => {
  const at = (detail: string) => correctionErrors(apiError(422, detail)).fields;
  const WINDOW = { from: String(T0), to: String(T0 + 3 * H) };
  const WIND = "5e7a1c2b-0000-4000-8000-0000000000aa";

  it("checks and sends the days of the clear-sky fill", () => {
    expect(METHODS).toHaveLength(13);
    expect(METHODS.slice(6, 9)).toEqual(["impute.kalman", "impute.clear_sky", "impute.power_curve"]);
    expect(operationErrors(form({ method: "impute.clear_sky" }))).toEqual({});
    for (const days of ["0", "61", "1.5", "many", ""]) {
      expect(operationErrors(form({ method: "impute.clear_sky", days })).days, days).toBe("Enter a whole number from 1 to 60.");
    }
    expect(operationErrors(form({ method: "impute.clear_sky", days: "60", binWidth: "wide", minBin: "0" }))).toEqual({});
    expect(paramsOf(form({ method: "impute.clear_sky" }))).toEqual({ days: 4 });
    expect(paramsOf(form({ method: "impute.clear_sky", days: " 9 ", sameWeekday: true }))).toEqual({ days: 9 });
    expect(operationBody(form({ method: "impute.clear_sky", days: "2" }))).toEqual({ method: "impute.clear_sky", params: { days: 2 }, ...WINDOW });
    expect(proposalBody(form({ method: "impute.clear_sky", days: "2" }))).toEqual({
      method: "impute.clear_sky",
      params: { days: 2 },
      ...WINDOW,
      reason: "modem down",
      finding_id: null,
    });
    expect(operationBody(form({ method: "impute.clear_sky", days: "0" }))).toBeNull();
  });

  it("checks and sends the bins of the power curve", () => {
    expect(operationErrors(form({ method: "impute.power_curve" }))).toEqual({});
    for (const binWidth of ["0", "-0.5", "wide", ""]) {
      expect(operationErrors(form({ method: "impute.power_curve", binWidth })).binWidth, binWidth).toBe("Enter a number above 0.");
    }
    for (const minBin of ["0", "-1", "2.5", "few", ""]) {
      expect(operationErrors(form({ method: "impute.power_curve", minBin })).minBin, minBin).toBe("Enter a whole number, 1 or more.");
    }
    expect(operationErrors(form({ method: "impute.power_curve", days: "many" }))).toEqual({});
    expect(paramsOf(form({ method: "impute.power_curve" }))).toEqual({ bin_width: 0.5, min_bin: 5 });
    expect(paramsOf(form({ method: "impute.power_curve", binWidth: " 1 ", minBin: "20" }))).toEqual({ bin_width: 1, min_bin: 20 });
    // The wind-speed series is the server's to find: the form sends none.
    expect(operationBody(form({ method: "impute.power_curve", binWidth: "0.25", minBin: "3" }))).toEqual({
      method: "impute.power_curve",
      params: { bin_width: 0.25, min_bin: 3 },
      ...WINDOW,
    });
    expect(operationBody(form({ method: "impute.power_curve", binWidth: "0" }))).toBeNull();
  });

  it("says a stored one in words, fills the form from it and previews it without the recorded series", () => {
    expect(operationWords("impute.clear_sky", {})).toBe("Fill gaps with the clear-sky curve (PV) (4 days before and after)");
    expect(operationWords("impute.clear_sky", { days: 1 })).toBe("Fill gaps with the clear-sky curve (PV) (1 day before and after)");
    expect(operationWords("impute.power_curve", { wind_speed_series_id: WIND })).toBe("Fill gaps from the wind speed (turbine) (bins of 0.5 m/s with 5 pairs or more)");
    expect(operationWords("impute.power_curve", { bin_width: 1, min_bin: 1, wind_speed_series_id: WIND })).toBe(
      "Fill gaps from the wind speed (turbine) (bins of 1 m/s with 1 pair or more)",
    );
    const sky = { method: "impute.clear_sky", params: { days: 7 }, window: WINDOW, reason: "inverter offline", finding_id: null };
    expect(formOfCorrection(sky)).toMatchObject({ method: "impute.clear_sky", days: "7", reason: "inverter offline" });
    expect(bodyOfCorrection(sky)).toEqual({ method: "impute.clear_sky", params: { days: 7 }, ...WINDOW });
    const curve = { method: "impute.power_curve", params: { bin_width: 1, min_bin: 20, wind_speed_series_id: WIND }, window: WINDOW, reason: "scada gap", finding_id: null };
    const filled = formOfCorrection(curve);
    expect(filled).toMatchObject({ method: "impute.power_curve", binWidth: "1", minBin: "20" });
    // Proposed again, and previewed, it names no wind-speed series: the API refuses the key.
    expect(proposalBody(filled)).toMatchObject({ method: "impute.power_curve", params: { bin_width: 1, min_bin: 20 } });
    expect(bodyOfCorrection(curve)).toEqual({ method: "impute.power_curve", params: { bin_width: 1, min_bin: 20 }, ...WINDOW });
    expect(curve.params.wind_speed_series_id).toBe(WIND);
    // Defaults the API left out read as the form's.
    expect(formOfCorrection({ ...curve, params: { wind_speed_series_id: WIND } })).toMatchObject({ binWidth: "0.5", minBin: "5" });
  });

  it("puts the API's refusals at the field they name, or at the repair", () => {
    expect(at("impute.clear_sky: days must be 1 to 60")).toEqual({ days: "impute.clear_sky: days must be 1 to 60" });
    expect(at("impute.power_curve: bin_width must be a number above 0")).toHaveProperty("binWidth");
    expect(at("impute.power_curve: min_bin must be at least 1")).toHaveProperty("minBin");
    expect(at("impute.clear_sky needs the series' location (latitude and longitude)")).toHaveProperty("method");
    expect(at("the series is not the power member of a turbine group with a wind speed")).toEqual({
      method: "the series is not the power member of a turbine group with a wind speed",
    });
  });
});

describe("the score after an approval", () => {
  const waiting = { version: 2, decidedAt: "2026-01-04T09:00:00.123900+00:00", since: 0 };
  const score = (computed_at: string, version = 3) => ({ version, computed_at });

  it("counts only a score computed after the decision, to the microsecond", () => {
    expect(scoreIncludes(null, waiting)).toBe(false);
    expect(scoreIncludes(score("2026-01-04T09:00:01Z", 1), waiting)).toBe(false);
    expect(scoreIncludes(score("2026-01-04T08:59:59Z"), waiting)).toBe(false);
    // The same millisecond: 100 µs is before 900 µs, and the decision's own instant is not after it.
    expect(scoreIncludes(score("2026-01-04T09:00:00.123100Z"), waiting)).toBe(false);
    expect(scoreIncludes(score("2026-01-04T09:00:00.123900Z"), waiting)).toBe(false);
    expect(scoreIncludes(score("2026-01-04T09:00:00.123901Z"), waiting)).toBe(true);
    expect(scoreIncludes(score("2026-01-04T09:00:00.124Z"), waiting)).toBe(true);
    expect(scoreIncludes(score("2026-01-04T08:00:00Z"), { ...waiting, decidedAt: null })).toBe(true);
  });
});
