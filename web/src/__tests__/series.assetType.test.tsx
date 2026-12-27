import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { Series } from "../types";
import { FAN_ID, PUMP_ID, assetType } from "./assetTypesFake";
import { renderApp, stubFetch } from "./helpers";
import { PI_ID, asRole, detail } from "./sourcesFake";
import { bodyOf } from "./suitesFake";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

const SID = "5e7a1c2b-0000-4000-8000-000000000001";
const T0 = 1_767_225_600_000_000_000;
const END = T0 + 72 * 3600e9;
const WINDOW = { from: String(T0), to: String(END) };
const TYPES = [assetType(), assetType({ id: FAN_ID, name: "Fan current" })];

function series(type: string | null): Series {
  const found = TYPES.find((t) => t.id === type);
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
    asset_type: found ? { id: found.id, name: found.name } : null,
    expected_interval_ns: 3600e9,
    metadata: {},
    latest_score: null,
    open_findings: 0,
    n_runs: 1,
    last_run_at: null,
  };
}

/** The series page's backend; the series' asset type follows the PATCH. */
function backend(initial: string | null, role: "viewer" | "editor") {
  const state = { type: initial, patches: [] as unknown[], asked: [] as string[] };
  stubFetch((url, init) => {
    const [path = ""] = url.split("?");
    if (path === `/api/series/${SID}` && init?.method === "PATCH") {
      const body = bodyOf(init) as { asset_type_id: string | null };
      state.patches.push(body);
      state.type = body.asset_type_id;
      return series(state.type);
    }
    if (path === `/api/series/${SID}`) return series(state.type);
    if (path === "/api/asset-types") {
      state.asked.push(url);
      return { items: TYPES };
    }
    if (path === `/api/sources/${PI_ID}`) return detail();
    if (path === `/api/series/${SID}/chart`) {
      return { window: WINDOW, extent: { start: String(T0), end: String(END) }, layer: "raw", width_px: 1200, n_raw: 2, ts: [String(T0), String(END)], values: [1, 2], quality: [] };
    }
    if (path === `/api/series/${SID}/profile`) return { window: WINDOW, profile: null, quality_counts: {}, band: null };
    if (path === `/api/series/${SID}/publications` || path === "/api/publish-targets" || path === `/api/series/${SID}/threshold-suggestions`) return { items: [] };
    if (path.startsWith(`/api/series/${SID}/`) || path === "/api/series-groups" || path === "/api/findings") return { items: [], next_cursor: null };
    throw new Error(`unexpected ${url}`);
  }, asRole(role));
  return state;
}

const panel = async () => within(await screen.findByRole("region", { name: "Metadata" }));

describe("series.assetType", () => {
  it("shows the asset type and lets an editor change it and take it away", async () => {
    const state = backend(PUMP_ID, "editor");
    const user = userEvent.setup();
    renderApp(`/series/${SID}`);
    const meta = await panel();
    expect(meta.getByRole("link", { name: "Pump pressure" }).getAttribute("href")).toBe(`/asset-types/${PUMP_ID}`);
    // The workspace's asset types are loaded when the editor asks for them.
    expect(state.asked).toEqual([]);
    await user.click(meta.getByRole("button", { name: "Change asset type" }));
    const menu = (await meta.findByRole("combobox", { name: "Asset type" })) as HTMLSelectElement;
    expect(within(menu).getAllByRole("option").map((o) => o.textContent)).toEqual(["none", "Pump pressure", "Fan current"]);
    expect(menu.value).toBe(PUMP_ID);

    await user.selectOptions(menu, FAN_ID);
    expect(await meta.findByRole("link", { name: "Fan current" })).toBeTruthy();
    expect(state.patches).toEqual([{ asset_type_id: FAN_ID }]);
    await waitFor(() => expect(meta.queryByRole("combobox", { name: "Asset type" })).toBeNull());

    await user.click(meta.getByRole("button", { name: "Change asset type" }));
    await user.selectOptions(await meta.findByRole("combobox", { name: "Asset type" }), "");
    await waitFor(() => expect(meta.queryByRole("link", { name: "Fan current" })).toBeNull());
    expect(state.patches).toEqual([{ asset_type_id: FAN_ID }, { asset_type_id: null }]);
    expect(meta.getByText("none")).toBeTruthy();
  });

  it("shows a viewer the asset type without the button", async () => {
    backend(null, "viewer");
    renderApp(`/series/${SID}`);
    const meta = await panel();
    expect(meta.getByText("Asset type")).toBeTruthy();
    expect(meta.getByText("none")).toBeTruthy();
    expect(meta.queryByRole("button", { name: "Change asset type" })).toBeNull();
  });
});
