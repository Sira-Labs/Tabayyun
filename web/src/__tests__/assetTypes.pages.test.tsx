import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { parseValue, sourceLabel, withThreshold } from "../assetTypes";
import { dialogs } from "../pages/admin/ui";
import { templateLines } from "../pages/RunReport";
import { whereText } from "../suiteParams";
import { json, renderApp, stubFetch } from "./helpers";
import { FAN_ID, PUMP_ID, assetType, assetTypesBackend } from "./assetTypesFake";
import { asRole } from "./sourcesFake";
import { CATALOGUE } from "./suitesFake";

afterEach(() => vi.restoreAllMocks());

/** The asset types backend with the check catalogue beside it. */
function backend(...args: Parameters<typeof assetTypesBackend>) {
  const fake = assetTypesBackend(...args);
  const route = (url: string, init?: RequestInit) => {
    if (url === "/api/checks/catalogue") return CATALOGUE;
    const answer = fake.route(url, init);
    if (answer === undefined) throw new Error(`unexpected ${init?.method ?? "GET"} ${url}`);
    return answer;
  };
  return { ...fake, route };
}

const rowsOf = (name: string) =>
  within(screen.getByRole("table", { name }))
    .getAllByRole("row")
    .slice(1)
    .map((row) => within(row).getAllByRole("cell").map((c) => c.textContent));

describe("assetTypes.list", () => {
  it("lists the asset types with their checks and series, and creates one", async () => {
    const { route, state } = backend([assetType(), assetType({ id: "x", name: "Valve", description: null, thresholds: {} })]);
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp("/asset-types");
    await screen.findByRole("table", { name: "Asset types, by name" });
    expect(rowsOf("Asset types, by name")).toEqual([
      ["Pump pressure", "Discharge pressure of the centrifugal pumps", "1", "1"],
      ["Valve", "", "0", "0"],
    ]);
    expect(screen.getByRole("link", { name: "Pump pressure" }).getAttribute("href")).toBe(`/asset-types/${PUMP_ID}`);
    expect(screen.getByRole("link", { name: "Asset types" }).getAttribute("href")).toBe("/asset-types");

    const form = within(screen.getByRole("form", { name: "New asset type" }));
    await user.type(form.getByLabelText("Name"), "Fan current");
    await user.type(form.getByLabelText("Description (optional)"), "Motor current of the fans");
    await user.click(form.getByRole("button", { name: "Create" }));
    expect(await screen.findByRole("link", { name: "Fan current" })).toBeTruthy();
    expect(state.sent).toEqual([
      { method: "POST", url: "/api/asset-types", body: { name: "Fan current", description: "Motor current of the fans" } },
    ]);
    expect((form.getByLabelText("Name") as HTMLInputElement).value).toBe("");

    // A refused name says why.
    state.refuse = json({ detail: "name_taken" }, 422);
    await user.type(form.getByLabelText("Name"), "fan current");
    await user.click(form.getByRole("button", { name: "Create" }));
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Could not create the asset type: Another asset type of this workspace has this name.",
    );
  });

  it("shows a viewer the list without the form", async () => {
    stubFetch(backend().route, asRole("viewer"));
    renderApp("/asset-types");
    await screen.findByRole("table", { name: "Asset types, by name" });
    expect(screen.queryByRole("form", { name: "New asset type" })).toBeNull();
  });

  it("says so when there are none", async () => {
    stubFetch(backend([]).route, asRole("editor"));
    renderApp("/asset-types");
    expect(await screen.findByText("No asset types yet.")).toBeTruthy();
  });
});

describe("assetTypes.detail", () => {
  it("sets and clears a threshold beside the check's default, and adds a check from the catalogue", async () => {
    const { route, state } = backend();
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp(`/asset-types/${PUMP_ID}`);
    expect(await screen.findByRole("heading", { name: "Pump pressure" })).toBeTruthy();
    await screen.findByRole("table", { name: "Thresholds of spike" });
    // Every parameter of the check: the type's value and the check's default.
    const inputs = () => ["threshold", "window", "two_sided"].map((p) => (screen.getByLabelText(`Value of spike ${p}`) as HTMLInputElement).value);
    expect(inputs()).toEqual(["8", "", ""]);
    expect(rowsOf("Thresholds of spike").map((cells) => [cells[0], cells[2]])).toEqual([
      ["threshold", "4"],
      ["window", "25"],
      ["two_sided", "true"],
    ]);
    expect(screen.getByText(/Version 3\./)).toBeTruthy();

    await user.type(screen.getByLabelText("Value of spike window"), "31");
    await user.click(screen.getByRole("button", { name: "Set spike window" }));
    await waitFor(() => expect(screen.getByText(/Version 4\./)).toBeTruthy());
    expect(state.sent.at(-1)).toEqual({
      method: "PATCH",
      url: `/api/asset-types/${PUMP_ID}`,
      // With the version the thresholds were read at, so that a stale copy is refused.
      body: { thresholds: { spike: { threshold: 8, window: 31 } }, version: 3 },
    });
    await user.click(screen.getByRole("button", { name: "Clear spike threshold" }));
    await waitFor(() => expect(screen.getByText(/Version 5\./)).toBeTruthy());
    expect(state.sent.at(-1)?.body).toEqual({ thresholds: { spike: { window: 31 } }, version: 4 });
    expect(inputs()).toEqual(["", "31", ""]);

    // A check across series cannot be added; a single-series one lists its parameters, with
    // those the core decides at run time named as such.
    const menu = screen.getByRole("combobox", { name: "Add a check" });
    expect(within(menu).getAllByRole("option").map((o) => o.textContent)).toEqual(["Choose a check…", "range"]);
    await user.selectOptions(menu, "range");
    await user.click(screen.getByRole("button", { name: "Add" }));
    expect(rowsOf("Thresholds of range").map((cells) => [cells[0], cells[2]])).toEqual([
      ["min", "from the metadata"],
      ["max", "from the metadata"],
      ["mode", "physical"],
      ["ignore", "[]"],
    ]);
    await user.type(screen.getByLabelText("Value of range mode"), "operational");
    await user.click(screen.getByRole("button", { name: "Set range mode" }));
    await waitFor(() => expect(state.sent.at(-1)?.body).toEqual({ thresholds: { spike: { window: 31 }, range: { mode: "operational" } }, version: 5 }));
    await waitFor(() => expect(screen.getByText(/Version 6\./)).toBeTruthy());

    // Refused thresholds name the place and what is wrong there.
    state.refuse = json({ detail: "invalid_thresholds", place: "thresholds[spike]", message: "window must be odd" }, 422);
    await user.clear(screen.getByLabelText("Value of spike window"));
    await user.type(screen.getByLabelText("Value of spike window"), "30");
    await user.click(screen.getByRole("button", { name: "Set spike window" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Could not save the threshold: thresholds[spike]: window must be odd");

    // A check is removed as a whole (the way out for one that is not installed any more).
    await user.click(screen.getByRole("button", { name: "Remove range" }));
    await waitFor(() => expect(state.sent.at(-1)?.body).toEqual({ thresholds: { spike: { window: 31 } }, version: 6 }));
    await waitFor(() => expect(screen.queryByRole("table", { name: "Thresholds of range" })).toBeNull());
  });

  it("adds series through the picker and removes one", async () => {
    const { route, state } = backend();
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp(`/asset-types/${PUMP_ID}`);
    const mine = () => within(screen.getByRole("list", { name: "Series of this type" })).getAllByRole("link").map((a) => a.textContent);
    await waitFor(() => expect(mine()).toEqual(["P-101.PT"]));
    expect(screen.getByRole("heading", { name: "Series (1)" })).toBeTruthy();

    await user.type(screen.getByLabelText("Add series: filter by name"), "p-10");
    await user.click(screen.getByRole("button", { name: "Search" }));
    const found = within(await screen.findByRole("list", { name: "Series found" }));
    expect(found.getAllByRole("listitem").map((li) => li.textContent)).toEqual(["P-101.PT P-101.PT.PVof this type", "P-102.PT P-102.PT.PVAdd"]);
    await user.click(found.getByRole("button", { name: "Add P-102.PT" }));
    await waitFor(() => expect(mine()).toEqual(["P-101.PT", "P-102.PT"]));
    expect(state.sent.at(-1)).toEqual({ method: "PUT", url: `/api/asset-types/${PUMP_ID}/series`, body: { series_ids: ["s2"] } });
    expect(await screen.findByRole("heading", { name: "Series (2)" })).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Remove P-101.PT" }));
    await waitFor(() => expect(mine()).toEqual(["P-102.PT"]));
    expect(state.sent.at(-1)).toEqual({ method: "DELETE", url: `/api/asset-types/${PUMP_ID}/series`, body: { series_ids: ["s1"] } });
  });

  it("renames, describes and deletes", async () => {
    const { route, state } = backend();
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp(`/asset-types/${PUMP_ID}`);
    const form = within(await screen.findByRole("form", { name: "Name and description" }));
    await user.clear(form.getByLabelText("Name"));
    await user.type(form.getByLabelText("Name"), "Pump, discharge");
    await user.clear(form.getByLabelText("Description"));
    await user.click(form.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("heading", { name: "Pump, discharge" })).toBeTruthy();
    expect(state.sent.at(-1)?.body).toEqual({ name: "Pump, discharge", description: null });

    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    await user.click(form.getByRole("button", { name: "Delete" }));
    expect(confirm).toHaveBeenCalledWith('Delete the asset type "Pump, discharge"? 1 series has no asset type afterwards.');
    expect(await screen.findByText("No asset types yet.")).toBeTruthy();
    expect(state.sent.at(-1)).toEqual({ method: "DELETE", url: `/api/asset-types/${PUMP_ID}`, body: null });
  });

  it("shows a viewer the values without inputs, and a missing type as such", async () => {
    stubFetch(backend().route, asRole("viewer"));
    renderApp(`/asset-types/${PUMP_ID}`);
    await screen.findByRole("table", { name: "Thresholds of spike" });
    // The defaults come with the catalogue.
    await waitFor(() => expect(rowsOf("Thresholds of spike")[0]).toEqual(["threshold", "8", "4"]));
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button", { name: /Remove|Set|Add|Delete/ })).toBeNull();
    renderApp(`/asset-types/${FAN_ID}`);
    expect((await screen.findByRole("alert")).textContent).toBe("This asset type does not exist (any more).");
  });
});

describe("assetTypes.model", () => {
  it("reads a parameter's input and lays it into the thresholds", () => {
    expect([" 8 ", "true", "[1, 2]", '"auto"', "operational", "  "].map(parseValue)).toEqual([8, true, [1, 2], "auto", "operational", undefined]);
    const start = { spike: { threshold: 8 } };
    expect(withThreshold(start, "spike", "window", 31)).toEqual({ spike: { threshold: 8, window: 31 } });
    expect(withThreshold(start, "range", "mode", "x")).toEqual({ spike: { threshold: 8 }, range: { mode: "x" } });
    // Clearing a check's last parameter drops the check.
    expect(withThreshold(start, "spike", "threshold", undefined)).toEqual({});
    expect(start).toEqual({ spike: { threshold: 8 } });
  });

  it("words the sources and a rule that asks for the asset type", () => {
    expect(sourceLabel({ source: "rule", rule: 1, asset_type: null })).toBe("rule 2");
    expect(sourceLabel({ source: "override", rule: null, asset_type: null })).toBe("suite");
    expect(sourceLabel({ source: "template", rule: null, asset_type: { id: "x", name: "Pump pressure" } })).toBe("asset type: Pump pressure");
    expect(["metadata", "baseline", "default"].map((source) => sourceLabel({ source: source as "default", rule: null, asset_type: null }))).toEqual([
      "metadata",
      "baseline",
      "default",
    ]);
    expect(
      templateLines([
        { asset_type: "a", name: "Pump pressure", version: 3, check: "spike", series: 12 },
        { asset_type: "b", name: "Fan current", version: 1, check: "spike", series: 0 },
      ]),
    ).toEqual([
      { key: "spike a", check: "spike", text: "Pump pressure (version 3) on 12 series" },
      { key: "spike b", check: "spike", text: "Fan current (version 1) decided no series" },
    ]);
    expect(whereText({ asset_type: ["Pump pressure", "Fan current"], unit: ["bar"] })).toBe("unit is bar, asset type is Pump pressure or Fan current");
  });
});
