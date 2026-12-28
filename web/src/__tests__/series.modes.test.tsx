import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { formatLocalTime } from "../format";
import { formOfModes, instantOf, localOf, modeBands, modeOfFinding, modesOf, modesOfForm, type ModesResponse, type OperatingModes } from "../operatingModes";
import type { Baseline } from "../seriesChart";
import type { Finding, Series } from "../types";
import { json, renderApp, stubFetch } from "./helpers";
import { PI_ID, asRole, detail } from "./sourcesFake";
import { CATALOGUE, DATASETS, VEE_PRESETS, bodyOf } from "./suitesFake";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

const SID = "5e7a1c2b-0000-4000-8000-000000000001";
const T0 = 1_767_225_600_000_000_000; // 2026-01-01T00:00:00Z
const H = 3600e9;
const END = T0 + 72 * H;
const WINDOW = { from: String(T0), to: String(END) };
// Stored to the second: the form's inputs show minutes, and an untouched window keeps its seconds.
const SEAL = { from: "2026-01-02T06:00:30Z", to: "2026-01-02T18:00:00Z", note: "seal change" };
const MODES: OperatingModes = { idle: { below: 0.5, min_duration: "10m" }, maintenance: [SEAL] };

function series(metadata: Record<string, unknown>): Series {
  return {
    id: SID,
    source_id: PI_ID,
    external_id: "P101.PT",
    name: "P-101.PT",
    unit: "bar",
    kind: "measurement",
    physical_min: 0,
    physical_max: 200,
    operational_min: null,
    operational_max: null,
    resolution: 0.01,
    non_negative: true,
    asset_path: null,
    asset_type: null,
    expected_interval_ns: 60e9,
    metadata,
    latest_score: null,
    open_findings: 0,
    n_runs: 1,
    last_run_at: null,
  };
}

function finding(id: string, evidence: Record<string, unknown>): Finding {
  return {
    id,
    check_id: "tby.completeness",
    series_id: SID,
    dimension: "completeness",
    severity: "medium",
    window: { start: T0 + 30 * H, end: T0 + 34 * H },
    score_impact: 0.1,
    summary: `Gap ${id}`,
    evidence,
    status: "open",
    status_reason: null,
    first_run_id: null,
    last_run_id: null,
    occurrences: 1,
    created_at: "",
    updated_at: "",
  };
}

const FOUND: ModesResponse = {
  defined: true,
  window: WINDOW,
  shares: { running: 0.8125, idle: 0.0208, maintenance: 0.1667 },
  windows: [
    { mode: "maintenance", from: String(T0 + 30 * H), to: String(T0 + 42 * H) },
    { mode: "idle", from: String(T0 + 25 * H), to: String(T0 + 26.5 * H) },
  ],
  truncated: false,
};

type State = {
  metadata: Record<string, unknown>;
  patches: { metadata: Record<string, unknown> }[];
  modes: string[];
  found: ModesResponse;
  findings: Finding[];
  baselines: Baseline[];
  /** What a PATCH answers instead of the stored series, once. */
  refuse: Response | null;
  /** A PATCH waits for this before it answers. */
  hold: Promise<void> | null;
};

/** The series page's backend; the series' metadata follows the PATCH. */
function backend(metadata: Record<string, unknown>, role: "viewer" | "editor" = "editor"): State {
  const state: State = { metadata, patches: [], modes: [], found: FOUND, findings: [], baselines: [], refuse: null, hold: null };
  stubFetch(async (url, init) => {
    const [path = "", query = ""] = url.split("?");
    if (path === `/api/series/${SID}` && init?.method === "PATCH") {
      const body = bodyOf(init) as { metadata: Record<string, unknown> };
      state.patches.push(body);
      await state.hold;
      if (state.refuse) {
        const answer = state.refuse;
        state.refuse = null;
        return answer;
      }
      state.metadata = body.metadata;
      return series(state.metadata);
    }
    if (path === `/api/series/${SID}`) return series(state.metadata);
    if (path === `/api/series/${SID}/modes`) {
      state.modes.push(query);
      return state.found;
    }
    if (path === `/api/sources/${PI_ID}`) return detail();
    if (path === `/api/series/${SID}/chart`) {
      return { window: WINDOW, extent: { start: String(T0), end: String(END) }, layer: "raw", width_px: 1200, n_raw: 2, ts: [String(T0), String(END)], values: [1, 2], quality: [] };
    }
    if (path === `/api/series/${SID}/profile`) return { window: WINDOW, profile: null, quality_counts: {}, band: null };
    if (path === `/api/series/${SID}/baselines`) return { items: state.baselines, next_cursor: null };
    if (path === "/api/findings") return { items: state.findings, next_cursor: null };
    if (path === `/api/series/${SID}/publications` || path === "/api/publish-targets" || path === `/api/series/${SID}/threshold-suggestions`) return { items: [] };
    if (path.startsWith(`/api/series/${SID}/`) || path === "/api/series-groups") return { items: [], next_cursor: null };
    throw new Error(`unexpected ${url}`);
  }, asRole(role));
  return state;
}

const metadataPanel = async () => within(await screen.findByRole("region", { name: "Metadata" }));
const input = (name: string) => screen.getByLabelText(name) as HTMLInputElement;

describe("series.modes: the editor", () => {
  it("shows the definition and lets an editor change the idle rule and add a window", async () => {
    const state = backend({ tag: "P-1", operating_modes: MODES });
    const user = userEvent.setup();
    renderApp(`/series/${SID}`);
    const meta = await metadataPanel();
    expect(meta.getByText("idle at or below 0.5 for 10m or longer")).toBeTruthy();
    const listed = within(meta.getByRole("list", { name: "Maintenance windows" })).getAllByRole("listitem");
    expect(listed.map((li) => li.textContent)).toEqual([
      `maintenance ${formatLocalTime(SEAL.from)} to ${formatLocalTime(SEAL.to)} (seal change)`,
    ]);

    await user.click(meta.getByRole("button", { name: "Edit operating modes" }));
    const form = within(screen.getByRole("form", { name: "Operating modes" }));
    expect((form.getByLabelText("Idle when the value is") as HTMLSelectElement).value).toBe("below");
    expect(input("Idle threshold (bar)").value).toBe("0.5");
    expect(input("Minimum duration").value).toBe("10m");
    // The tests run in Asia/Riyadh (UTC+3): the stored instants in local time, to the minute.
    expect(input("Maintenance window 1: from").value).toBe("2026-01-02T09:00");
    expect(input("Maintenance window 1: note").value).toBe("seal change");

    await user.selectOptions(form.getByLabelText("Idle when the value is"), "above");
    await user.clear(input("Idle threshold (bar)"));
    await user.type(input("Idle threshold (bar)"), "99");
    await user.clear(input("Minimum duration"));
    await user.type(input("Minimum duration"), "1h");
    await user.click(form.getByRole("button", { name: "Add maintenance window" }));
    fireEvent.change(input("Maintenance window 2: from"), { target: { value: "2026-01-03T09:00" } });
    fireEvent.change(input("Maintenance window 2: to"), { target: { value: "2026-01-03T12:30" } });
    // Someone else changed another key of the metadata meanwhile: the save keeps it.
    state.metadata = { ...state.metadata, tag: "P-2" };
    await user.click(form.getByRole("button", { name: "Save operating modes" }));

    await waitFor(() => expect(screen.queryByRole("form", { name: "Operating modes" })).toBeNull());
    expect(state.patches).toEqual([
      {
        metadata: {
          tag: "P-2",
          operating_modes: {
            idle: { above: 99, min_duration: "1h" },
            // The untouched window keeps its stored instants; the new one is local time as an instant.
            maintenance: [SEAL, { from: "2026-01-03T06:00:00Z", to: "2026-01-03T09:30:00Z" }],
          },
        },
      },
    ]);
    expect(await meta.findByText("idle at or above 99 for 1h or longer")).toBeTruthy();
    expect(within(meta.getByRole("list", { name: "Maintenance windows" })).getAllByRole("listitem")).toHaveLength(2);
  });

  it("takes the definition away and leaves the other metadata", async () => {
    const state = backend({ tag: "P-1", operating_modes: MODES });
    const user = userEvent.setup();
    renderApp(`/series/${SID}`);
    const meta = await metadataPanel();
    await user.click(meta.getByRole("button", { name: "Edit operating modes" }));
    await user.selectOptions(screen.getByLabelText("Idle when the value is"), "none");
    expect(screen.queryByLabelText("Idle threshold (bar)")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Remove maintenance window 1" }));
    await user.click(screen.getByRole("button", { name: "Save operating modes" }));
    await waitFor(() => expect(state.patches).toEqual([{ metadata: { tag: "P-1" } }]));
    expect(await meta.findByText("none defined")).toBeTruthy();
    // Without a definition the page has no modes panel and asks for no modes.
    await waitFor(() => expect(screen.queryByRole("region", { name: "Operating modes" })).toBeNull());
  });

  it("says what is wrong before it sends, and what the server refuses", async () => {
    const state = backend({});
    const user = userEvent.setup();
    renderApp(`/series/${SID}`);
    const meta = await metadataPanel();
    expect(meta.getByText("none defined")).toBeTruthy();
    await user.click(meta.getByRole("button", { name: "Edit operating modes" }));
    await user.selectOptions(screen.getByLabelText("Idle when the value is"), "below");
    await user.click(screen.getByRole("button", { name: "Save operating modes" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Give the idle threshold as a number.");
    await user.type(input("Idle threshold (bar)"), "0.5");
    expect(screen.queryByRole("alert")).toBeNull();
    await user.clear(input("Minimum duration"));
    await user.type(input("Minimum duration"), "5s");
    await user.click(screen.getByRole("button", { name: "Save operating modes" }));
    expect(screen.getByRole("alert").textContent).toBe("Give the minimum duration as 30s to 30d, such as 10m.");
    await user.clear(input("Minimum duration"));
    await user.type(input("Minimum duration"), "10m");
    await user.click(screen.getByRole("button", { name: "Add maintenance window" }));
    fireEvent.change(input("Maintenance window 1: from"), { target: { value: "2026-01-03T09:00" } });
    await user.click(screen.getByRole("button", { name: "Save operating modes" }));
    expect(screen.getByRole("alert").textContent).toBe("Maintenance window 1: give both From and To.");
    fireEvent.change(input("Maintenance window 1: to"), { target: { value: "2026-01-03T08:00" } });
    await user.click(screen.getByRole("button", { name: "Save operating modes" }));
    expect(screen.getByRole("alert").textContent).toBe("Maintenance window 1: To must be later than From.");
    expect(state.patches).toEqual([]);

    fireEvent.change(input("Maintenance window 1: to"), { target: { value: "2026-01-03T10:00" } });
    state.refuse = json(
      { detail: [{ loc: ["body", "metadata.operating_modes.idle.below"], msg: "must be a finite number", type: "value_error" }] },
      422,
    );
    await user.click(screen.getByRole("button", { name: "Save operating modes" }));
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Could not save the operating modes: metadata.operating_modes.idle.below: must be a finite number",
    );
    // The form stays as it was typed, and the next save goes through.
    expect(input("Idle threshold (bar)").value).toBe("0.5");
    await user.click(screen.getByRole("button", { name: "Save operating modes" }));
    await waitFor(() => expect(screen.queryByRole("form", { name: "Operating modes" })).toBeNull());
    expect(state.patches).toHaveLength(2);
    expect(await meta.findByText("idle at or below 0.5 for 10m or longer")).toBeTruthy();
  });

  it("keeps a form that was edited while the save ran", async () => {
    const state = backend({ operating_modes: MODES });
    let release = () => {};
    state.hold = new Promise((resolve) => (release = resolve));
    const user = userEvent.setup();
    renderApp(`/series/${SID}`);
    const meta = await metadataPanel();
    await user.click(meta.getByRole("button", { name: "Edit operating modes" }));
    await user.clear(input("Idle threshold (bar)"));
    await user.type(input("Idle threshold (bar)"), "0.8");
    await user.click(screen.getByRole("button", { name: "Save operating modes" }));
    await waitFor(() => expect(state.patches).toHaveLength(1));
    // While the request runs the editor goes on typing.
    await user.type(input("Idle threshold (bar)"), "5");
    release();
    await waitFor(() => expect((screen.getByRole("button", { name: "Save operating modes" }) as HTMLButtonElement).disabled).toBe(false));
    expect(input("Idle threshold (bar)").value).toBe("0.85");
    expect((state.patches[0]!.metadata.operating_modes as OperatingModes).idle).toEqual({ below: 0.8, min_duration: "10m" });
    // What was saved is stored; the form holds what was typed since.
    expect((state.metadata.operating_modes as OperatingModes).idle?.below).toBe(0.8);
  });

  it("shows a viewer the definition without the button", async () => {
    backend({ operating_modes: MODES }, "viewer");
    renderApp(`/series/${SID}`);
    const meta = await metadataPanel();
    expect(meta.getByText("Operating modes")).toBeTruthy();
    expect(meta.getByText("idle at or below 0.5 for 10m or longer")).toBeTruthy();
    expect(meta.getByRole("list", { name: "Maintenance windows" })).toBeTruthy();
    expect(meta.queryByRole("button", { name: "Edit operating modes" })).toBeNull();
  });
});

describe("series.modes: the windows of the range", () => {
  it("lists the shares and the idle and maintenance windows of the chart's range", async () => {
    const state = backend({ operating_modes: MODES }, "viewer");
    renderApp(`/series/${SID}`);
    const panel = within(await screen.findByRole("region", { name: "Operating modes" }));
    const shares = within(await panel.findByRole("list", { name: "Idle and maintenance windows" }));
    expect(shares.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      `maintenance ${formatLocalTime(T0 + 30 * H)} · 12h`,
      `idle ${formatLocalTime(T0 + 25 * H)} · 1h 30m`,
    ]);
    const terms = panel.getAllByRole("term").map((t) => t.textContent);
    const values = panel.getAllByRole("definition").map((d) => d.textContent);
    expect(Object.fromEntries(terms.map((t, i) => [t, values[i]]))).toEqual({ running: "81.3 %", idle: "2.1 %", maintenance: "16.7 %" });
    // Asked for the range the chart shows.
    expect(state.modes).toEqual([`from=${T0}&to=${END}`]);
    expect(panel.queryByText(/Only the newest/)).toBeNull();
  });

  it("says when there are more windows than are listed, and when there are none", async () => {
    const state = backend({ operating_modes: MODES }, "viewer");
    state.found = { ...FOUND, truncated: true };
    const first = renderApp(`/series/${SID}`);
    const panel = within(await screen.findByRole("region", { name: "Operating modes" }));
    expect(await panel.findByText("Only the newest 2 windows are listed. Zoom in to see the others.")).toBeTruthy();
    first.unmount();

    state.found = { ...FOUND, shares: { running: 1, idle: 0, maintenance: 0 }, windows: [] };
    renderApp(`/series/${SID}`);
    const empty = within(await screen.findByRole("region", { name: "Operating modes" }));
    expect(await empty.findByText("No idle or maintenance window in this range.")).toBeTruthy();
  });

  it("is not there, and asks nothing, for a series without modes", async () => {
    const state = backend({ tag: "P-1" });
    renderApp(`/series/${SID}`);
    await metadataPanel();
    await screen.findByText("No findings in this range.");
    expect(screen.queryByRole("region", { name: "Operating modes" })).toBeNull();
    expect(state.modes).toEqual([]);
  });
});

describe("series.modes: findings and the baseline", () => {
  it("shows a finding's mode when its evidence has one", async () => {
    const state = backend({ operating_modes: MODES });
    state.findings = [finding("a", { mode: "idle" }), finding("b", { mode: "maintenance" }), finding("c", { mode: "running" }), finding("d", {})];
    renderApp(`/series/${SID}`);
    const list = within(await screen.findByRole("region", { name: "Findings in this range" }));
    const row = async (id: string) => within((await list.findByText(`Gap ${id}`)).closest("li")!);
    expect((await row("a")).getByTestId("finding-mode").textContent).toBe("while idle");
    expect((await row("b")).getByTestId("finding-mode").textContent).toBe("in maintenance");
    expect((await row("c")).getByTestId("finding-mode").textContent).toBe("while running");
    expect((await row("d")).queryByTestId("finding-mode")).toBeNull();
  });

  it("shows the running and the idle band beside the whole one", async () => {
    const state = backend({ operating_modes: MODES });
    const profile = {
      p001: 0.2,
      median: 49.9,
      p999: 50.5,
      by_mode: { running: { p001: 49.5, median: 50, p999: 50.5 }, idle: { p001: 0.2, median: 0.2, p999: 0.2 } },
    };
    state.baselines = [
      {
        version: 3,
        created_at: "2026-01-04T02:00:00Z",
        trigger: "schedule",
        window: WINDOW,
        n_samples: 4320,
        excluded: { bad: 0, findings: 0, windows: [] },
        thresholds: [],
        band: null,
        profile,
      },
    ];
    renderApp(`/series/${SID}`);
    const panel = within(await screen.findByRole("region", { name: "Baseline" }));
    const table = within(await panel.findByRole("table", { name: "Band of each operating mode" }));
    const rows = table.getAllByRole("row").map((r) => Array.from(r.querySelectorAll("th, td")).map((c) => c.textContent));
    expect(rows).toEqual([
      ["Samples", "p0.1", "Median", "p99.9"],
      ["whole", "0.2", "49.9", "50.5"],
      ["running", "49.5", "50", "50.5"],
      ["idle", "0.2", "0.2", "0.2"],
    ]);
  });

  it("shows no bands for a baseline without profiles per mode", async () => {
    const state = backend({});
    state.baselines = [
      { version: 1, created_at: "2026-01-04T02:00:00Z", trigger: "schedule", window: WINDOW, n_samples: 10, excluded: { bad: 0, findings: 0, windows: [] }, thresholds: [], band: null, profile: { p001: 1, median: 2, p999: 3, by_mode: {} } },
    ];
    renderApp(`/series/${SID}`);
    const panel = within(await screen.findByRole("region", { name: "Baseline" }));
    expect(await panel.findByText(/Version 1/)).toBeTruthy();
    expect(panel.queryByRole("table")).toBeNull();
  });
});

describe("series.modes: the model", () => {
  it("reads a definition from the metadata", () => {
    expect(modesOf(undefined)).toBeNull();
    expect(modesOf({})).toBeNull();
    expect(modesOf({ operating_modes: {} })).toBeNull();
    expect(modesOf({ operating_modes: "idle" })).toBeNull();
    expect(modesOf({ operating_modes: { idle: null, maintenance: [] } })).toBeNull();
    expect(modesOf({ operating_modes: MODES })).toEqual(MODES);
    expect(modesOf({ operating_modes: { maintenance: [SEAL] } })).toEqual({ idle: null, maintenance: [SEAL] });
  });

  it("turns a form into a definition and back", () => {
    const form = formOfModes(MODES);
    expect(form).toEqual({
      side: "below",
      threshold: "0.5",
      minDuration: "10m",
      windows: [{ from: "2026-01-02T09:00", to: "2026-01-02T21:00", note: "seal change", stored: SEAL }],
    });
    expect(modesOfForm(form)).toEqual({ modes: MODES });
    expect(formOfModes(null)).toEqual({ side: "none", threshold: "", minDuration: "10m", windows: [] });
    expect(modesOfForm(formOfModes(null))).toEqual({ modes: null });
    // An edited bound is the local time as an instant, the untouched one keeps its stored
    // seconds; a note of spaces is no note.
    const edited = { ...form, windows: [{ ...form.windows[0]!, to: "2026-01-02T22:00", note: "  " }] };
    expect(modesOfForm(edited)).toEqual({
      modes: { idle: MODES.idle, maintenance: [{ from: "2026-01-02T06:00:30Z", to: "2026-01-02T19:00:00Z" }] },
    });
    expect(modesOfForm({ ...form, minDuration: "31d" })).toEqual({ error: "Give the minimum duration as 30s to 30d, such as 10m." });
    expect(modesOfForm({ ...form, threshold: "low" })).toEqual({ error: "Give the idle threshold as a number." });
    const long = { ...form, windows: [{ from: "2026-01-02T09:00", to: "2026-01-02T10:00", note: "x".repeat(201) }] };
    expect(modesOfForm(long)).toEqual({ error: "Maintenance window 1: the note can be at most 200 characters." });
    const many = { ...form, windows: Array.from({ length: 201 }, () => form.windows[0]!) };
    expect(modesOfForm(many)).toEqual({ error: "A series can have at most 200 maintenance windows." });
  });

  it("converts between instants and the inputs' local time", () => {
    expect(localOf("2026-01-02T06:00:30Z")).toBe("2026-01-02T09:00");
    expect(localOf("soon")).toBe("");
    expect(instantOf("2026-01-02T09:00")).toBe("2026-01-02T06:00:00Z");
    expect(instantOf("")).toBeNull();
  });

  it("reads a finding's mode and a baseline's bands", () => {
    expect(modeOfFinding({ evidence: { mode: "idle" } })).toBe("idle");
    expect(modeOfFinding({ evidence: { mode: "physical" } })).toBeNull();
    expect(modeOfFinding({ evidence: {} })).toBeNull();
    expect(modeBands({ p001: 1, by_mode: {} })).toBeNull();
    expect(modeBands({ p001: 1 })).toBeNull();
    // An idle profile without samples has no band.
    expect(modeBands({ p001: 1, median: 2, p999: 3, by_mode: { running: { p001: 1, median: 2, p999: 3 }, idle: { median: null } } })).toEqual([
      { mode: "whole", p001: 1, median: 2, p999: 3 },
      { mode: "running", p001: 1, median: 2, p999: 3 },
    ]);
  });
});

describe("suites.form: the catalogue", () => {
  it("marks the checks that judge the running samples only", async () => {
    const catalogue = [{ ...CATALOGUE[0]!, mode_aware: true }, { ...CATALOGUE[1]!, mode_aware: false }, CATALOGUE[2]!];
    stubFetch((url) => {
      if (url === "/api/checks/catalogue") return catalogue;
      if (url === "/api/datasets?limit=100") return DATASETS;
      if (url === "/api/suites/presets") return VEE_PRESETS;
      throw new Error(`unexpected ${url}`);
    }, asRole("editor"));
    renderApp("/suites/new");
    const spike = within(await screen.findByRole("group", { name: "spike" }));
    expect(spike.getByText("running samples only").getAttribute("title")).toBe(
      "On a series with operating modes this check judges the running samples only",
    );
    for (const id of ["range", "drift"]) expect(within(screen.getByRole("group", { name: id })).queryByText("running samples only")).toBeNull();
  });
});
