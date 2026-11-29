import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import { fileNameOf } from "../download";
import { downloadErrorText, exportUrl, failureWords, outcomeSentence, publicationPolling, shouldPoll } from "../publishing";
import { WORKSPACE_HEADER } from "../workspace";
import { H, SID, T0, END, TARGET_ID, backend, chart, correction, publication, series, target, type Fake } from "./correctionsFake";
import { json, renderApp } from "./helpers";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

const POLLING = { ...publicationPolling };
beforeEach(() => {
  publicationPolling.intervalMs = 20;
});
afterEach(() => {
  Object.assign(publicationPolling, POLLING);
  vi.restoreAllMocks();
});

const APPROVED = correction({ status: "approved", version: 3, decided_by: { id: "u1", name: "Ana" }, decided_at: "2026-01-04T09:00:00Z" });
const TABLE = target({ id: "70000000-0000-4000-8000-000000000002", name: "Analytics table", type: "sql_table", config: {} });
const OFF = target({ id: "70000000-0000-4000-8000-000000000003", name: "Old export", enabled: false });

async function page(fake: Fake, path = `/series/${SID}`) {
  const user = userEvent.setup();
  const view = renderApp(path);
  await screen.findByTestId("series-chart");
  const section = await screen.findByRole("region", { name: "Corrections" });
  await waitFor(() => expect(fake.publicationReads).toBeGreaterThan(0));
  return { user, section, ...view };
}

/** What the browser is handed as downloads: the file names. */
function downloads(): string[] {
  const names: string[] = [];
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => undefined }));
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    names.push(this.download);
  });
  return names;
}

describe("series.publish", () => {
  it("downloads the layer and range the chart shows as Parquet or CSV", async () => {
    const fake = backend({ role: "viewer", corrections: [APPROVED] });
    const saved = downloads();
    const { user, section } = await page(fake, `/series/${SID}?from=${T0 + 24 * H}&to=${T0 + 48 * H}&layer=corrected@latest`);
    const button = within(section).getByRole("button", { name: "Download" });
    expect(button.getAttribute("aria-haspopup")).toBe("menu");
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(within(section).queryByRole("menu")).toBeNull();

    await user.click(button);
    const menu = within(section).getByRole("menu", { name: "Download as" });
    const items = within(menu).getAllByRole("menuitem");
    expect(items.map((i) => i.textContent)).toEqual(["Parquet", "CSV"]);
    expect(document.activeElement).toBe(items[0]);
    const href = `/api/series/${SID}/export?from=${T0 + 24 * H}&to=${T0 + 48 * H}&layer=corrected%40latest&format=csv`;
    expect(items[1]!.getAttribute("href")).toBe(href);
    // Arrow keys move, Escape closes and gives the focus back.
    await user.keyboard("{ArrowDown}");
    expect(document.activeElement).toBe(items[1]);
    await user.keyboard("{Escape}");
    expect(within(section).queryByRole("menu")).toBeNull();
    expect(document.activeElement).toBe(button);

    await user.click(button);
    await user.click(within(section).getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(saved).toEqual(["f-12-corrected-v3.csv"]));
    expect(within(section).queryByRole("menu")).toBeNull();
    expect(Object.fromEntries(fake.exports[0]!)).toEqual({
      from: String(T0 + 24 * H),
      to: String(T0 + 48 * H),
      layer: "corrected@latest",
      format: "csv",
    });
    const fetched = vi.mocked(fetch).mock.calls.find(([url]) => url === href);
    expect((fetched?.[1]?.headers as Record<string, string>)[WORKSPACE_HEADER]).toBe("w1");

    // The raw layer names no layer; the whole extent is what the chart shows without a range.
    await user.click(screen.getByRole("button", { name: "Raw" }));
    await waitFor(() => expect(screen.getByTestId("chart-layer").textContent).toBe("Raw layer"));
    await user.click(button);
    await user.click(within(section).getByRole("menuitem", { name: "Parquet" }));
    await waitFor(() => expect(saved).toEqual(["f-12-corrected-v3.csv", "f-12-raw.parquet"]));
    expect(Object.fromEntries(fake.exports[1]!)).toEqual({ from: String(T0 + 24 * H), to: String(T0 + 48 * H), format: "parquet" });
  });

  it("downloads the layer of the chart on screen while another layer loads or fails", async () => {
    const fake = backend({ role: "viewer", corrections: [APPROVED] });
    const saved = downloads();
    const { user, section } = await page(fake, `/series/${SID}?layer=corrected@latest`);
    await waitFor(() => expect(screen.getByTestId("chart-layer").textContent).toBe("Corrected layer, version 3"));
    // The raw chart does not arrive: the corrected one stays on screen.
    let arrive: (answer: unknown) => void = () => undefined;
    fake.onChart = (q) => (q.get("layer") ? chart(q) : new Promise((resolve) => (arrive = resolve)));
    await user.click(screen.getByRole("button", { name: "Raw" }));
    await waitFor(() => expect(fake.charts.at(-1)!.get("layer")).toBeNull());
    expect(screen.getByTestId("chart-layer").textContent).toBe("Corrected layer, version 3");
    const button = within(section).getByRole("button", { name: "Download" });
    expect(button.getAttribute("title")).toBe("The corrected layer, in the range the chart shows");
    await user.click(button);
    expect(within(section).getByRole("menuitem", { name: "CSV" }).getAttribute("href")).toContain("layer=corrected%40latest");
    await user.click(within(section).getByRole("menuitem", { name: "CSV" }));
    await waitFor(() => expect(saved).toEqual(["f-12-corrected-v3.csv"]));
    expect(fake.exports[0]!.get("layer")).toBe("corrected@latest");

    // It fails: still the corrected chart, and still its download.
    arrive(json({ detail: "cache_unavailable" }, 503));
    expect(await screen.findByText(/Could not load the chart/)).toBeTruthy();
    expect(screen.getByTestId("chart-layer").textContent).toBe("Corrected layer, version 3");
    await user.click(button);
    await user.click(within(section).getByRole("menuitem", { name: "Parquet" }));
    await waitFor(() => expect(saved).toEqual(["f-12-corrected-v3.csv", "f-12-corrected-v3.parquet"]));
    expect(fake.exports[1]!.get("layer")).toBe("corrected@latest");

    // Once the raw chart is there, the download is of it.
    fake.onChart = undefined;
    await user.click(screen.getByRole("button", { name: "Corrected" }));
    await user.click(screen.getByRole("button", { name: "Raw" }));
    await waitFor(() => expect(screen.getByTestId("chart-layer").textContent).toBe("Raw layer"));
    await user.click(button);
    await user.click(within(section).getByRole("menuitem", { name: "Parquet" }));
    await waitFor(() => expect(saved).toHaveLength(3));
    expect(fake.exports[2]!.get("layer")).toBeNull();
  });

  it("says in words why a download failed", async () => {
    const fake = backend({ role: "viewer" });
    const saved = downloads();
    fake.onExport = () => json({ detail: "window_too_large" }, 422);
    const { user, section } = await page(fake);
    await user.click(within(section).getByRole("button", { name: "Download" }));
    await user.click(within(section).getByRole("menuitem", { name: "Parquet" }));
    const alert = await within(section).findByRole("alert");
    expect(alert.textContent).toContain("This range holds too many rows to download. Zoom in or pick a shorter range.");
    expect(Object.fromEntries(fake.exports[0]!)).toEqual({ from: String(T0), to: String(END), format: "parquet" });
    expect(saved).toEqual([]);
    await user.click(within(alert).getByRole("button", { name: "Dismiss" }));
    expect(within(section).queryByRole("alert")).toBeNull();
    expect(downloadErrorText(new ApiError(404, "no_data"))).toBe("There is no data in this range.");
    expect(downloadErrorText(new ApiError(503, "cache_unavailable"))).toMatch(/could not be read/);
    expect(downloadErrorText(new ApiError(500, "boom"))).toBe("boom");
  });

  it("lists the series' publications with target, version, rows, time, state and a failure in words", async () => {
    const failed = publication({
      id: "b0000000-0000-4000-8000-000000000002",
      target: { id: TABLE.id, name: "Analytics table", type: "sql_table" },
      status: "failed",
      error: "write_failed",
      rows: null,
      location: null,
      correction_id: null,
      requested_by: { id: "u2", name: "Ben" },
    });
    const fake = backend({ role: "viewer", corrections: [APPROVED], targets: [target(), TABLE], publications: [failed, publication()] });
    const { section } = await page(fake);
    const list = await within(section).findByRole("list", { name: "Published" });
    const [first, second] = within(list).getAllByRole("listitem");
    expect(first!.textContent).toContain("Analytics table");
    expect(first!.textContent).toContain("failed");
    expect(first!.textContent).toContain("version 3");
    expect(first!.textContent).toContain("by hand, Ben");
    expect(first!.textContent).toContain("Failed: The target could not be written.");
    expect(second!.textContent).toContain("Billing export");
    expect(second!.textContent).toContain("published");
    expect(second!.textContent).toContain("1,234 rows");
    expect(second!.textContent).toContain("2026-01-04 12:00:02 UTC+03:00");
    expect(second!.textContent).toContain("after an approval");
    expect(second!.textContent).toContain(`w1/billing/${SID}.parquet`);
    // A viewer reads and downloads, and publishes nothing.
    expect(within(section).queryByRole("button", { name: "Publish now" })).toBeNull();
    expect(within(section).queryByRole("combobox", { name: "Target" })).toBeNull();
    expect(within(section).getByRole("button", { name: "Download" })).toBeTruthy();
    // No correction carries a "published" state (ADR-0019).
    const corrections = within(section).getByRole("list", { name: "Corrections of this series" });
    expect(within(corrections).queryByText("published")).toBeNull();
  });

  it("publishes now to a chosen enabled target and polls the queued publication", async () => {
    const fake = backend({ corrections: [APPROVED], targets: [target(), TABLE, OFF] });
    const { user, section } = await page(fake);
    expect(await within(section).findByText(/Not published yet\. Every approval publishes/)).toBeTruthy();
    const select = (await within(section).findByRole("combobox", { name: "Target" })) as HTMLSelectElement;
    expect([...select.options].map((o) => o.textContent)).toEqual(["Billing export", "Analytics table"]);
    await user.selectOptions(select, TABLE.id);
    await user.click(within(section).getByRole("button", { name: "Publish now" }));
    await waitFor(() => expect(fake.publishes).toEqual([{ target_id: TABLE.id }]));
    const list = await within(section).findByRole("list", { name: "Published" });
    expect(await within(list).findByText("Waiting to be written…")).toBeTruthy();
    expect(within(section).getByText("Publishing to Analytics table is queued.")).toBeTruthy();

    // The list is read again while it is queued, and stops once it is not.
    const reads = fake.publicationReads;
    await waitFor(() => expect(fake.publicationReads).toBeGreaterThan(reads + 1));
    fake.publications = fake.publications.map((p) => ({ ...p, status: "published", version: 3, rows: 72, finished_at: "2026-01-04T10:00:00Z" }));
    expect(await within(list).findByText("72 rows")).toBeTruthy();
    expect(within(list).queryByText("Waiting to be written…")).toBeNull();
    const settled = fake.publicationReads;
    await new Promise((r) => setTimeout(r, 100));
    expect(fake.publicationReads).toBe(settled);

    // A refusal is said in words.
    fake.onPublish = () => json({ detail: "target_disabled" }, 422);
    await user.click(within(section).getByRole("button", { name: "Publish now" }));
    expect((await within(section).findByRole("alert")).textContent).toBe("Could not publish it: The target is disabled.");
  });

  it("offers Publish now only with a corrected layer and an enabled target", async () => {
    const none = backend({ corrections: [correction()], targets: [target()] });
    const first = await page(none);
    await within(first.section).findByText(/Not published yet/);
    expect(within(first.section).queryByRole("button", { name: "Publish now" })).toBeNull();
    first.unmount();

    const disabled = backend({ corrections: [APPROVED], targets: [OFF] });
    const second = await page(disabled);
    await within(second.section).findByText(/Not published yet/);
    expect(within(second.section).queryByRole("button", { name: "Publish now" })).toBeNull();
    second.unmount();

    const empty = backend({ corrections: [APPROVED] });
    const third = await page(empty);
    expect(await within(third.section).findByText("This workspace has no publish target. An admin adds one under Admin, Publish targets.")).toBeTruthy();
    expect(within(third.section).queryByRole("button", { name: "Publish now" })).toBeNull();
  });

  it("offers Publish now for a series with a corrected score whose approvals are beyond the list", async () => {
    // The list holds the newest corrections only: here none of them is approved.
    const fake = backend({ corrections: [correction({ status: "rejected" })], targets: [target()] });
    fake.series = series({ corrected_score: { overall: 80, computed_at: "2026-01-04T00:00:00Z", version: 240, raw: { overall: 61 } } });
    const { user, section } = await page(fake);
    await user.click(await within(section).findByRole("button", { name: "Publish now" }));
    await waitFor(() => expect(fake.publishes).toEqual([{ target_id: TARGET_ID }]));
  });

  it("looks for the publications an approval's job makes", async () => {
    const computed = correction();
    const fake = backend({ corrections: [computed], targets: [target()] });
    const { user, section } = await page(fake);
    await user.click(within(section).getByRole("button", { name: /Version 1/ }));
    await user.click(await within(section).findByRole("button", { name: "Approve" }));
    await waitFor(() => expect(fake.decisions).toHaveLength(1));
    // Nothing is queued yet: the worker has not made the publication.
    const reads = fake.publicationReads;
    await waitFor(() => expect(fake.publicationReads).toBeGreaterThan(reads + 2));
    fake.publications = [publication({ correction_id: computed.id, version: 1 })];
    const list = await within(section).findByRole("list", { name: "Published" });
    expect(within(list).getByText("version 1")).toBeTruthy();
    const settled = fake.publicationReads;
    await new Promise((r) => setTimeout(r, 100));
    expect(fake.publicationReads).toBe(settled);
  });

  it("decides when to poll, and puts outcomes and names in words", () => {
    const queued = publication({ status: "queued" });
    const done = publication();
    const waiting = { correctionId: "c9", since: 1000 };
    expect(shouldPoll([queued, done], null, 0, 0)).toBe(true);
    expect(shouldPoll([done], null, 1, 0)).toBe(false);
    expect(shouldPoll(undefined, null, 1, 0)).toBe(false);
    expect(shouldPoll([done], waiting, 1, 2000)).toBe(true);
    expect(shouldPoll([done], waiting, 0, 2000)).toBe(false);
    expect(shouldPoll([publication({ correction_id: "c9" })], waiting, 1, 2000)).toBe(false);
    expect(shouldPoll([done], waiting, 1, 1000 + POLLING.timeoutMs)).toBe(false);
    expect(outcomeSentence(done)).toBe("Published to Billing export, version 3.");
    expect(outcomeSentence(publication({ status: "failed", error: "too_large" }))).toBe(
      "Publishing to Billing export failed: The series has more rows than a publication may write.",
    );
    expect(failureWords("something_new")).toBe("something_new");
    expect(failureWords(null)).toBe("It failed.");
    expect(exportUrl(SID, { from: 1, to: 2 }, "raw", "parquet")).toBe(`/api/series/${SID}/export?from=1&to=2&format=parquet`);
    expect(fileNameOf(new Headers({ "Content-Disposition": 'attachment; filename="a-raw.csv"' }), "x.csv")).toBe("a-raw.csv");
    expect(fileNameOf(new Headers(), "x.csv")).toBe("x.csv");
    expect(fileNameOf(new Headers({ "Content-Disposition": 'attachment; filename="../a.csv"' }), "x.csv")).toBe("x.csv");
    expect(TARGET_ID).toBe(target().id);
  });
});
