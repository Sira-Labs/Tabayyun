import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { WHY } from "./assetTypesFake";
import { json, renderApp, stubFetch } from "./helpers";
import { asRole } from "./sourcesFake";
import { DATASETS, DATASET_ID, SUITE_ID, suite } from "./suitesFake";

afterEach(() => vi.restoreAllMocks());

/** The suite's page with its dataset and the resolution for one series; `asked` records the
 * requests the panel made. */
function backend(stored = suite()) {
  const asked: string[] = [];
  const route = (url: string) => {
    if (url === `/api/suites/${stored.id}`) return stored;
    if (url.startsWith("/api/runs?")) return { items: [], next_cursor: null };
    if (url === `/api/suites/${stored.id}/yaml`) return { yaml: "suite: x\n" };
    asked.push(url);
    if (url === `/api/datasets/${DATASET_ID}`) return { ...DATASETS.items[0], series: [{ id: "s1", external_id: "P-101.PT" }, { id: "s2", external_id: "F-7.I" }] };
    if (url === `/api/suites/${stored.id}/thresholds?series_id=s1`) return WHY;
    if (url === `/api/suites/${stored.id}/thresholds?series_id=s2`) return json({ detail: "series not found" }, 404);
    throw new Error(`unexpected ${url}`);
  };
  return { route, asked };
}

describe("suites.why", () => {
  it("names the source of each threshold for a chosen series", async () => {
    const { route, asked } = backend();
    stubFetch(route, asRole("viewer"));
    const user = userEvent.setup();
    renderApp(`/suites/${SUITE_ID}`);
    const panel = within(await screen.findByRole("region", { name: "Why this threshold, for a series" }));
    // Nothing is asked before the panel is opened.
    expect(asked).toEqual([]);
    await user.click(panel.getByRole("button", { name: "Choose a series of the dataset" }));
    const menu = await panel.findByRole("combobox", { name: "Series" });
    expect(within(menu).getAllByRole("option").map((o) => o.textContent)).toEqual(["Choose a series…", "P-101.PT", "F-7.I"]);
    await user.selectOptions(menu, "s1");

    const rows = (check: string) =>
      within(panel.getByRole("table", { name: `Thresholds of ${check} on P-101.PT` }))
        .getAllByRole("row")
        .slice(1)
        .map((row) => within(row).getAllByRole("cell").map((c) => c.textContent));
    expect(await panel.findByText("P-101.PT: asset type Pump pressure")).toBeTruthy();
    expect(rows("spike")).toEqual([
      ["threshold", "8", "asset type: Pump pressure"],
      ["window", "11", "rule 2"],
      ["two_sided", "false", "suite"],
    ]);
    expect(rows("range")).toEqual([
      ["min", "—", "metadata"],
      ["max", "—", "baseline"],
      ["mode", "physical", "default"],
    ]);
    // The note of a value decided at run time is the badge's tooltip.
    expect(panel.getByText("metadata").getAttribute("title")).toBe("the series' physical minimum");
    expect(panel.getByText(/not run on this series/).textContent).toBe("flat: not run on this series (rule 1)");
    expect(asked).toEqual([`/api/datasets/${DATASET_ID}`, `/api/suites/${SUITE_ID}/thresholds?series_id=s1`]);

    // A series that is gone says so.
    await user.selectOptions(menu, "s2");
    expect((await panel.findByRole("alert")).textContent).toContain("Could not resolve the thresholds");
  });

  it("has nothing to ask without a dataset", async () => {
    const { route, asked } = backend(suite({ dataset_id: null, dataset_name: null }));
    stubFetch(route, asRole("editor"));
    renderApp(`/suites/${SUITE_ID}`);
    const panel = within(await screen.findByRole("region", { name: "Why this threshold, for a series" }));
    expect(panel.getByText("The suite has no dataset, so it has no series to ask about.")).toBeTruthy();
    expect(panel.queryByRole("button")).toBeNull();
    expect(asked).toEqual([]);
  });
});
