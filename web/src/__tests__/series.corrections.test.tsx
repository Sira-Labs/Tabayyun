import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { STALE_TEXT, correctionPolling, localSeconds, rescorePolling } from "../corrections";
import { END, FINDING_ID, H, SID, T0, backend, correction, type Fake } from "./correctionsFake";
import { json, renderApp } from "./helpers";

// jsdom has no canvas: the uPlot wrapper is replaced, and what the page hands it is recorded.
const plots = vi.hoisted(() => [] as { opts: Record<string, unknown>; data: unknown; setData: ReturnType<typeof vi.fn> }[]);
vi.mock("../components/chart/uplot", () => ({
  createPlot: (opts: Record<string, unknown>, data: unknown) => {
    const setData = vi.fn();
    plots.push({ opts, data, setData });
    return { setData, redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") };
  },
}));

const POLLING = { ...correctionPolling };
const RESCORE = { ...rescorePolling };
beforeEach(() => {
  plots.length = 0;
  correctionPolling.intervalMs = 20;
  rescorePolling.intervalMs = 20;
});
afterEach(() => {
  Object.assign(correctionPolling, POLLING);
  Object.assign(rescorePolling, RESCORE);
});

const seriesCount = (p: { opts: Record<string, unknown> }) => (p.opts.series as unknown[]).length;
/** The series chart's plot (one line) and the previews' (two). */
const mainPlot = () => plots.find((p) => seriesCount(p) === 2)!;
const previewPlots = () => plots.filter((p) => seriesCount(p) === 3);

async function page(fake: Fake, path = `/series/${SID}`) {
  const user = userEvent.setup();
  const view = renderApp(path);
  await screen.findByTestId("series-chart");
  await waitFor(() => expect(plots.length).toBeGreaterThan(0));
  const section = await screen.findByRole("region", { name: "Corrections" });
  await waitFor(() => expect(fake.lists).toBeGreaterThan(0));
  return { user, section, ...view };
}

/** A drag of the plot area: uPlot's setSelect hook with the dragged pixels (an hour per pixel). */
function drag(left: number, width: number) {
  const setSelect = (mainPlot().opts.hooks as { setSelect: ((u: unknown) => void)[] }).setSelect[0]!;
  setSelect({ select: { left, width }, posToVal: (px: number) => T0 / 1e9 + px * 3600, setSelect: vi.fn() });
}

async function openForm(user: ReturnType<typeof userEvent.setup>, section: HTMLElement) {
  await user.click(await within(section).findByRole("button", { name: "Correct a window" }));
  return within(section).getByRole("form", { name: "Correct a window" });
}

const setWindow = (form: HTMLElement, from: number, to: number) => {
  fireEvent.change(within(form).getByLabelText("From"), { target: { value: localSeconds(from) } });
  fireEvent.change(within(form).getByLabelText("To"), { target: { value: localSeconds(to) } });
};

describe("series.corrections", () => {
  it("marks the window by a drag in select mode, and zooms again after it", async () => {
    const fake = backend();
    const { user, section, router } = await page(fake);
    const form = await openForm(user, section);
    const toggle = within(form).getByRole("button", { name: "Select on chart" });
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(within(form).getByRole("button", { name: "Propose" })).toHaveProperty("disabled", true);
    expect(within(form).getByText("To propose: mark a window, give a reason.")).toBeTruthy();

    await user.click(toggle);
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByTestId("series-chart").getAttribute("aria-label")).toMatch(/Drag to mark the window to correct/);
    drag(10, 5);
    // The drag marked the window: the URL (the chart's range) did not change.
    await waitFor(() => expect((within(form).getByLabelText("From") as HTMLInputElement).value).toContain(localSeconds(T0 + 10 * H).slice(0, 16)));
    expect(router.state.location.search).toEqual({});
    expect(screen.getByText("Window to correct")).toBeTruthy();
    // Keys keep their meaning in select mode.
    screen.getByTestId("series-chart").focus();
    await user.keyboard("+");
    await waitFor(() => expect(router.state.location.search).toEqual({ from: String(T0 + 18 * H), to: String(T0 + 54 * H) }));

    await user.type(within(form).getByLabelText("Reason"), "modem down");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(1));
    expect(fake.proposals[0]).toEqual({
      method: "impute.linear",
      params: {},
      from: String(T0 + 10 * H),
      to: String(T0 + 15 * H),
      reason: "modem down",
      finding_id: null,
    });

    // Leaving the mode restores drag-to-zoom.
    const again = await openForm(user, section);
    await user.click(within(again).getByRole("button", { name: "Select on chart" }));
    await user.click(within(again).getByRole("button", { name: "Select on chart" }));
    drag(20, 4);
    await waitFor(() => expect(router.state.location.search).toEqual({ from: String(T0 + 20 * H), to: String(T0 + 24 * H) }));
  });

  it("takes a typed window and the visible one", async () => {
    const fake = backend();
    const { user, section } = await page(fake, `/series/${SID}?from=${T0 + 24 * H}&to=${T0 + 48 * H}`);
    const form = await openForm(user, section);
    setWindow(form, T0 + 6 * H, T0 + 4 * H);
    fireEvent.blur(within(form).getByLabelText("To"));
    expect(within(form).getByRole("alert").textContent).toBe("To must be later than From.");
    setWindow(form, T0 + 4 * H, T0 + 6 * H);
    expect(within(form).queryByRole("alert")).toBeNull();
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(fake.previews).toHaveLength(1));
    expect(fake.previews[0]).toMatchObject({ from: String(T0 + 4 * H), to: String(T0 + 6 * H) });

    await user.click(within(form).getByRole("button", { name: "Use the visible window" }));
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(fake.previews).toHaveLength(2));
    expect(fake.previews[1]).toMatchObject({ from: String(T0 + 24 * H), to: String(T0 + 48 * H) });
  });

  it("fills the window from the selected finding and remembers it", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    expect(screen.queryByRole("button", { name: "Correct this window" })).toBeNull();
    await user.click(await screen.findByRole("button", { name: /gap of 3 h/ }));
    await user.click(await screen.findByRole("button", { name: "Correct this window" }));
    const form = within(section).getByRole("form", { name: "Correct a window" });
    expect(within(form).getByText("From the finding: gap of 3 h")).toBeTruthy();
    await waitFor(() => expect(document.activeElement?.textContent).toBe("Correct a window"));
    await user.type(within(form).getByLabelText("Reason"), "modem down, see ticket 4711");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(1));
    expect(fake.proposals[0]).toMatchObject({ from: String(T0 + 30 * H), to: String(T0 + 33 * H), finding_id: FINDING_ID });
    expect(await within(section).findByText("Correction proposed as version 1.")).toBeTruthy();
  });

  it("previews: the sentence, both curves, the ranges as a table; a change clears it", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    const form = await openForm(user, section);
    expect(within(form).getByRole("button", { name: "Preview" })).toHaveProperty("disabled", true);
    setWindow(form, T0 + 30 * H, T0 + 34 * H);
    fireEvent.change(within(form).getByLabelText("Largest gap to fill"), { target: { value: "6h" } });
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    const shown = await within(form).findByTestId("correction-preview");
    expect(within(shown).getByRole("status").textContent).toBe("12 samples added, 0 changed, 0 removed; 0 could not be estimated");
    expect(fake.previews[0]).toEqual({
      method: "impute.linear",
      params: { max_gap_ns: String(6 * H) },
      from: String(T0 + 30 * H),
      to: String(T0 + 34 * H),
      width: 1200,
    });
    expect(within(shown).getByText(/Computed on the raw layer/)).toBeTruthy();
    await waitFor(() => expect(previewPlots()).toHaveLength(1));
    const s = (T0 + 29 * H) / 1e9;
    expect(previewPlots()[0]!.data).toEqual([
      [s, s + 3600, s + 5 * 3600],
      [1, undefined, 4],
      [1, 2, 4],
    ]);
    const table = within(shown).getByRole("button", { name: "View as table" });
    expect(table.getAttribute("aria-expanded")).toBe("false");
    await user.click(table);
    expect(within(within(shown).getByRole("table")).getAllByRole("row")).toHaveLength(2);
    expect(fake.proposals).toHaveLength(0);

    // The reason is not part of what is previewed; the repair and its fields are.
    await user.type(within(form).getByLabelText("Reason"), "why");
    expect(within(form).queryByTestId("correction-preview")).toBeTruthy();
    fireEvent.change(within(form).getByLabelText("Largest gap to fill"), { target: { value: "1h" } });
    expect(within(form).queryByTestId("correction-preview")).toBeNull();
    fireEvent.change(within(form).getByLabelText("Largest gap to fill"), { target: { value: "6h" } });
    expect(within(form).queryByTestId("correction-preview")).toBeTruthy();
    await user.selectOptions(within(form).getByLabelText("Repair"), "Mask (mark as bad)");
    expect(within(form).queryByTestId("correction-preview")).toBeNull();
    expect(within(form).queryByLabelText("Largest gap to fill")).toBeNull();
    setWindow(form, T0 + 30 * H, T0 + 35 * H);
    expect(within(form).queryByTestId("correction-preview")).toBeNull();

    // A refused preview says why, at its field.
    fake.onPreview = () => json({ detail: "window_too_large" }, 422);
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    expect((await within(form).findByRole("alert")).textContent).toMatch(/too many samples to correct at once/);
  });

  it("shows the fields of each repair and a 422 at its field", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    const form = await openForm(user, section);
    const repair = within(form).getByLabelText("Repair");
    expect(within(repair).getAllByRole("option")).toHaveLength(13);
    await user.selectOptions(repair, "Clamp to limits");
    expect(within(form).getByLabelText("Minimum (kW)")).toBeTruthy();
    expect(within(form).getByLabelText("Maximum (kW)")).toBeTruthy();
    await user.selectOptions(repair, "Remove duplicate timestamps");
    expect(within(within(form).getByLabelText("Keep")).getAllByRole("option")).toHaveLength(3);
    await user.selectOptions(repair, "Fill gaps like the same time on other days");
    expect((within(form).getByLabelText("Days before and after") as HTMLInputElement).value).toBe("4");
    expect(within(form).getByLabelText("Same weekday only")).toBeTruthy();
    await user.selectOptions(repair, "Scale and shift");
    expect(within(form).getByLabelText("Scale")).toBeTruthy();
    expect(within(form).getByLabelText("Offset (kW)")).toBeTruthy();
    await user.selectOptions(repair, "Resample to a grid");
    const grid = within(form).getByLabelText("Grid step");
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "meter clock");
    // A duration that cannot be read keeps the form from being proposed.
    await user.type(grid, "soon");
    fireEvent.blur(grid);
    expect(within(form).getByRole("alert").textContent).toBe("Type a duration such as 15m, 1h or 1d.");
    expect(within(form).getByRole("button", { name: "Propose" })).toHaveProperty("disabled", true);
    await user.clear(grid);
    await user.type(grid, "15m");
    expect(within(form).queryByRole("alert")).toBeNull();

    fake.onPropose = () => json({ detail: "align.resample: grid_ns must be positive" }, 422);
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    const alert = await within(form).findByRole("alert");
    expect(alert.textContent).toBe("align.resample: grid_ns must be positive");
    expect(alert.id).toBe("correction-grid-error");
    expect(grid.getAttribute("aria-describedby")).toBe("correction-grid-error");
    expect(fake.proposals[0]).toMatchObject({ method: "align.resample", params: { grid_ns: "900000000000" } });
    // The message belongs to what was sent: a change takes it away.
    await user.type(grid, " ");
    await user.type(within(form).getByLabelText("Reason"), "!");
    expect(within(form).queryByRole("alert")).toBeNull();

    fake.onPropose = () => json({ detail: "finding_not_found" }, 422);
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    expect((await within(form).findByRole("alert")).textContent).toMatch(/no longer exists/);
    fake.onPropose = undefined;
    await user.type(within(form).getByLabelText("Reason"), "!");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(within(section).queryByRole("form")).toBeNull());
    expect(within(section).getByText(/Resample to a grid \(every 15m\)/)).toBeTruthy();
  });

  it("proposes a fill with the rhythm and one with a smoothed level, and lists both", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    let form = await openForm(user, section);
    await user.selectOptions(within(form).getByLabelText("Repair"), "Fill gaps with the series' rhythm");
    expect(within(form).getByText(/empty is one day/)).toBeTruthy();
    expect((within(form).getByLabelText("Periods before and after") as HTMLInputElement).value).toBe("4");
    expect(within(form).queryByLabelText("Largest gap to fill")).toBeNull();
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "meter offline");
    // A period that is no duration keeps the form from being proposed.
    const period = within(form).getByLabelText("Period of the rhythm");
    await user.type(period, "daily");
    fireEvent.blur(period);
    expect(within(form).getByRole("alert").textContent).toBe("Type a duration such as 15m, 1h or 1d.");
    expect(within(form).getByRole("button", { name: "Propose" })).toHaveProperty("disabled", true);
    await user.clear(period);
    await user.type(period, "7d");
    const periods = within(form).getByLabelText("Periods before and after");
    await user.clear(periods);
    await user.type(periods, "2");
    // The core's refusal of the period is shown at the period.
    fake.onPropose = () => json({ detail: "impute.seasonal: period_ns must be at least two sampling intervals" }, 422);
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    expect((await within(form).findByRole("alert")).id).toBe("correction-period-error");
    fake.onPropose = undefined;
    await user.type(within(form).getByLabelText("Reason"), "!");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(within(section).queryByRole("form")).toBeNull());
    expect(fake.proposals[1]).toMatchObject({ method: "impute.seasonal", params: { period_ns: String(7 * 24 * H), periods: 2 }, from: String(T0), to: String(T0 + 4 * H) });
    expect(within(section).getByText("Fill gaps with the series' rhythm (period 7d, 2 periods before and after)")).toBeTruthy();

    form = await openForm(user, section);
    await user.selectOptions(within(form).getByLabelText("Repair"), "Fill gaps with a smoothed level");
    expect(within(form).getByText(/empty fills from the level alone/)).toBeTruthy();
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "meter offline");
    await user.type(within(form).getByLabelText("Largest gap to fill"), "6h");
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    await within(form).findByTestId("correction-preview");
    expect(fake.previews.at(-1)).toMatchObject({ method: "impute.kalman", params: { max_gap_ns: String(6 * H) } });
    await user.type(within(form).getByLabelText("Period of the rhythm"), "1d");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(within(section).queryByRole("form")).toBeNull());
    expect(fake.proposals[2]).toMatchObject({ method: "impute.kalman", params: { period_ns: String(24 * H), periods: 4, max_gap_ns: String(6 * H) } });
    expect(within(section).getByText("Fill gaps with a smoothed level (period 1d, 4 periods before and after, gaps up to 6h)")).toBeTruthy();
  });

  it("proposes a clear-sky fill and a power-curve fill, and shows a stored one of each (spec 066)", async () => {
    const WIND = "5e7a1c2b-0000-4000-8000-0000000000aa";
    const stored = [
      correction({ id: "c0000000-0000-4000-8000-000000000002", version: 2, method: "impute.clear_sky", params: { days: 7 } }),
      correction({ method: "impute.power_curve", params: { bin_width: 1, min_bin: 20, wind_speed_series_id: WIND } }),
    ];
    const fake = backend({ corrections: stored });
    const { user, section } = await page(fake);
    // The stored ones are listed in words.
    expect(await within(section).findByText("Fill gaps with the clear-sky curve (PV) (7 days before and after)")).toBeTruthy();
    expect(within(section).getByText("Fill gaps from the wind speed (turbine) (bins of 1 m/s with 20 pairs or more)")).toBeTruthy();
    // Opened, the power curve names where its wind speed came from, and its preview is
    // asked without that series: the API finds it again.
    await user.click(within(section).getByRole("button", { name: /Version 1/ }));
    const link = await within(section).findByRole("link", { name: "the turbine's wind-speed series" });
    expect(link.getAttribute("href")).toBe(`/series/${WIND}`);
    await waitFor(() => expect(fake.previews.length).toBe(1));
    expect(fake.previews[0]).toMatchObject({ method: "impute.power_curve", params: { bin_width: 1, min_bin: 20 } });
    expect(fake.previews[0]!.params).not.toHaveProperty("wind_speed_series_id");
    await user.click(within(section).getByRole("button", { name: /Version 2/ }));
    await waitFor(() => expect(fake.previews.length).toBe(2));
    expect(fake.previews[1]).toMatchObject({ method: "impute.clear_sky", params: { days: 7 } });
    // The clear-sky fill has no such line.
    expect(within(section).queryByRole("link", { name: "the turbine's wind-speed series" })).toBeNull();

    let form = await openForm(user, section);
    await user.selectOptions(within(form).getByLabelText("Repair"), "Fill gaps with the clear-sky curve (PV)");
    expect(within(form).getByText(/The series needs a location/)).toBeTruthy();
    const days = within(form).getByLabelText("Days before and after");
    expect((days as HTMLInputElement).value).toBe("4");
    expect(within(form).queryByLabelText("Same weekday only")).toBeNull();
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "inverter offline");
    await user.clear(days);
    await user.type(days, "61");
    fireEvent.blur(days);
    expect(within(form).getByRole("alert").textContent).toBe("Enter a whole number from 1 to 60.");
    expect(within(form).getByRole("button", { name: "Propose" })).toHaveProperty("disabled", true);
    await user.clear(days);
    await user.type(days, "2");
    // A series without a location is refused by the API: the message shows at the repair.
    fake.onPropose = () => json({ detail: "impute.clear_sky needs the series' location (latitude and longitude)" }, 422);
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    expect((await within(form).findByRole("alert")).textContent).toBe("impute.clear_sky needs the series' location (latitude and longitude)");
    fake.onPropose = undefined;
    await user.type(within(form).getByLabelText("Reason"), "!");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(within(section).queryByRole("form")).toBeNull());
    expect(fake.proposals.at(-1)).toMatchObject({ method: "impute.clear_sky", params: { days: 2 }, from: String(T0), to: String(T0 + 4 * H) });
    expect(within(section).getByText("Fill gaps with the clear-sky curve (PV) (2 days before and after)")).toBeTruthy();

    form = await openForm(user, section);
    await user.selectOptions(within(form).getByLabelText("Repair"), "Fill gaps from the wind speed (turbine)");
    expect(within(form).getByText(/must be the power of a turbine group/)).toBeTruthy();
    const width = within(form).getByLabelText("Wind-speed bin (m/s)");
    const pairs = within(form).getByLabelText("Pairs a bin needs");
    expect([(width as HTMLInputElement).value, (pairs as HTMLInputElement).value]).toEqual(["0.5", "5"]);
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "scada gap");
    await user.clear(width);
    await user.type(width, "0");
    fireEvent.blur(width);
    expect(within(form).getByRole("alert").textContent).toBe("Enter a number above 0.");
    expect(within(form).getByRole("button", { name: "Preview" })).toHaveProperty("disabled", true);
    await user.clear(width);
    await user.type(width, "1");
    await user.clear(pairs);
    await user.type(pairs, "20");
    // A series outside a turbine group: the API's refusal of the preview shows at the repair.
    fake.onPreview = () => json({ detail: "the series is not the power member of a turbine group with a wind speed" }, 422);
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    expect((await within(form).findByRole("alert")).textContent).toBe("the series is not the power member of a turbine group with a wind speed");
    fake.onPreview = undefined;
    await user.type(within(form).getByLabelText("Reason"), "!");
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    await within(form).findByTestId("correction-preview");
    expect(fake.previews.at(-1)).toMatchObject({ method: "impute.power_curve", params: { bin_width: 1, min_bin: 20 } });
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(within(section).queryByRole("form")).toBeNull());
    expect(fake.proposals.at(-1)).toMatchObject({ method: "impute.power_curve", params: { bin_width: 1, min_bin: 20 } });
    expect(fake.proposals.at(-1)!.params).not.toHaveProperty("wind_speed_series_id");
  });

  it("keeps a form that was changed while its proposal was on the way", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    const form = await openForm(user, section);
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "first");
    let answer: (r: Response) => void = () => {};
    fake.onPropose = () => new Promise<Response>((resolve) => (answer = resolve));
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(1));
    await user.type(within(form).getByLabelText("Reason"), " and more");
    answer(json(correction({ version: 1, status: "proposed", reason: "first" }), 201));
    expect(await within(section).findByText("Correction proposed as version 1.")).toBeTruthy();
    // The newer draft is still there, open, with what was typed since.
    expect((within(section).getByLabelText("Reason") as HTMLTextAreaElement).value).toBe("first and more");
  });

  it("keeps a form whose edit does not change what would be sent", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    const form = await openForm(user, section);
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "first");
    let answer: (r: Response) => void = () => {};
    fake.onPropose = () => new Promise<Response>((resolve) => (answer = resolve));
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(1));
    // The reason is trimmed when sent, so a space leaves the body as it was.
    await user.type(within(form).getByLabelText("Reason"), " ");
    answer(json(correction({ version: 1, status: "proposed", reason: "first" }), 201));
    expect(await within(section).findByText("Correction proposed as version 1.")).toBeTruthy();
    expect((within(section).getByLabelText("Reason") as HTMLTextAreaElement).value).toBe("first ");
  });

  it("lists the corrections and follows a proposed one until it is computed", async () => {
    const proposed = correction({ status: "proposed", stats: null, computed_at: null, version: 2, id: "c0000000-0000-4000-8000-000000000002" });
    const failed = correction({ status: "failed", stats: null, error: "window too large", version: 1 });
    const fake = backend({ corrections: [proposed, failed] });
    const { section } = await page(fake);
    const list = await within(section).findByRole("list", { name: "Corrections of this series" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]!).getByText("Version 2")).toBeTruthy();
    expect(within(rows[0]!).getByText("proposed")).toBeTruthy();
    expect(within(rows[0]!).getByText("Being computed…")).toBeTruthy();
    expect(within(rows[0]!).getByText("Fill gaps on a straight line (gaps up to 6h)")).toBeTruthy();
    expect(within(rows[0]!).getByText(/proposed by Ana/)).toBeTruthy();
    expect(within(rows[1]!).getByText("Failed: window too large")).toBeTruthy();

    // It is read again while one is proposed, and no longer once none is.
    await waitFor(() => expect(fake.lists).toBeGreaterThan(2));
    fake.corrections = [{ ...proposed, status: "computed", stats: correction().stats, computed_at: "2026-01-04T08:00:01Z" }, failed];
    expect(await within(list).findByText("3 samples added, 0 changed, 0 removed; 0 could not be estimated")).toBeTruthy();
    expect(within(list).getByText("computed")).toBeTruthy();
    const settled = fake.lists;
    await new Promise((r) => setTimeout(r, 120));
    expect(fake.lists).toBe(settled);
  });

  it("says when there are none, and when the list cannot be read", async () => {
    const fake = backend();
    const { section, unmount } = await page(fake);
    expect(await within(section).findByText("No corrections yet.")).toBeTruthy();
    unmount();
    const broken = backend();
    Object.defineProperty(broken, "corrections", {
      get: () => {
        throw new Error("down");
      },
    });
    renderApp(`/series/${SID}`);
    const again = await screen.findByRole("region", { name: "Corrections" });
    expect((await within(again).findByRole("alert")).textContent).toMatch(/Could not load the corrections/);
  });

  it("opens one with its reason, ranges and preview, and approves it with a note", async () => {
    const fake = backend({ corrections: [correction()] });
    const { user, section } = await page(fake);
    const row = await within(section).findByRole("button", { name: /Version 1/ });
    expect(row.getAttribute("aria-expanded")).toBe("false");
    await user.click(row);
    expect(row.getAttribute("aria-expanded")).toBe("true");
    const item = within(section).getByRole("listitem");
    expect(within(item).getByText("modem down, see ticket 4711")).toBeTruthy();
    expect(within(item).getByText("the raw layer")).toBeTruthy();
    expect(await within(item).findByRole("table")).toBeTruthy();
    // Its preview is asked again for its repair and window.
    expect(await within(item).findByTestId("correction-preview")).toBeTruthy();
    expect(fake.previews[0]).toEqual({
      method: "impute.linear",
      params: { max_gap_ns: String(6 * H) },
      from: String(T0 + 30 * H),
      to: String(T0 + 33 * H),
      width: 1200,
    });

    const reads = { series: fake.seriesReads, charts: fake.charts.length, profiles: fake.profiles.length };
    fake.series = { ...fake.series, corrected_score: { overall: 94, computed_at: "2026-01-04T09:00:02Z", version: 1, raw: { overall: 61 } } };
    await user.type(within(item).getByLabelText("Note (optional)"), "checked against the ticket");
    await user.click(within(item).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(fake.decisions).toEqual([{ id: correction().id, action: "approve", body: { note: "checked against the ticket" } }]));
    // The series (its scores), the chart and the profile are read again.
    await waitFor(() => expect(fake.seriesReads).toBeGreaterThan(reads.series));
    await waitFor(() => expect(fake.charts.length).toBeGreaterThan(reads.charts));
    await waitFor(() => expect(fake.profiles.length).toBeGreaterThan(reads.profiles));
    expect(await screen.findByText(/94\.0 corrected/)).toBeTruthy();
    expect(await within(item).findByText("approved")).toBeTruthy();
    expect(await within(item).findByText(/Note: checked against the ticket/)).toBeTruthy();
    expect(within(item).queryByRole("button", { name: "Approve" })).toBeNull();
    expect(within(item).queryByRole("button", { name: "Reject" })).toBeNull();
    expect(within(item).queryByTestId("correction-preview")).toBeNull();
    // Now there is a corrected layer to switch to.
    expect(screen.getByRole("group", { name: "Layer" })).toBeTruthy();
  });

  it("keeps looking for the corrected score after an approval", async () => {
    const fake = backend({ corrections: [correction()] });
    const { user, section } = await page(fake);
    await user.click(await within(section).findByRole("button", { name: /Version 1/ }));
    await user.click(await within(section).findByRole("button", { name: "Approve" }));
    await waitFor(() => expect(fake.decisions).toHaveLength(1));
    const reads = fake.seriesReads;
    await waitFor(() => expect(fake.seriesReads).toBeGreaterThan(reads + 2));
    // A score from before the decision does not count, whatever its version (an older
    // version approved after a newer one is scored under the newer one's number).
    fake.series = { ...fake.series, corrected_score: { overall: 90, computed_at: "2026-01-04T08:59:00Z", version: 3, raw: { overall: 61 } } };
    expect(await screen.findByText(/90\.0 corrected/)).toBeTruthy();
    const before = fake.seriesReads;
    await waitFor(() => expect(fake.seriesReads).toBeGreaterThan(before + 2));
    // The job stored the score: the pair shows and the page stops asking.
    fake.series = { ...fake.series, corrected_score: { overall: 94, computed_at: "2026-01-04T09:00:02Z", version: 3, raw: { overall: 61 } } };
    expect(await screen.findByText(/94\.0 corrected/)).toBeTruthy();
    const settled = fake.seriesReads;
    await new Promise((r) => setTimeout(r, 120));
    expect(fake.seriesReads).toBe(settled);
  });

  it("rejects a computed and a proposed one", async () => {
    const computed = correction();
    const proposed = correction({ id: "c0000000-0000-4000-8000-000000000002", version: 2, status: "proposed", stats: null, computed_at: null });
    const fake = backend({ corrections: [proposed, computed] });
    const { user, section } = await page(fake);
    await user.click(await within(section).findByRole("button", { name: /Version 2/ }));
    const second = within(section).getAllByRole("listitem")[0]!;
    // A proposed one can only be rejected.
    expect(within(second).queryByRole("button", { name: "Approve" })).toBeNull();
    await user.click(within(second).getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(fake.decisions).toEqual([{ id: proposed.id, action: "reject", body: { note: null } }]));
    expect(await within(second).findByText("rejected")).toBeTruthy();

    await user.click(within(section).getByRole("button", { name: /Version 1/ }));
    const first = within(section).getAllByRole("listitem")[1]!;
    await user.type(await within(first).findByLabelText("Note (optional)"), "wrong window");
    await user.click(within(first).getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(fake.decisions[1]).toEqual({ id: computed.id, action: "reject", body: { note: "wrong window" } }));
    expect(await within(first).findByText(/Note: wrong window/)).toBeTruthy();
  });

  it("says when an approval is stale and fills the form to propose it again", async () => {
    const stale = correction({ finding_id: FINDING_ID });
    const fake = backend({ corrections: [stale] });
    fake.onDecide = () => json({ detail: "stale" }, 409);
    const { user, section } = await page(fake);
    await user.click(await within(section).findByRole("button", { name: /Version 1/ }));
    await user.click(await within(section).findByRole("button", { name: "Approve" }));
    expect((await within(section).findByRole("alert")).textContent).toBe(STALE_TEXT);
    expect(STALE_TEXT).toBe("Another correction of this window was approved since this one was computed. Propose it again.");

    await user.click(within(section).getByRole("button", { name: "Propose again" }));
    const form = within(section).getByRole("form", { name: "Correct a window" });
    expect((within(form).getByLabelText("Repair") as HTMLSelectElement).value).toBe("impute.linear");
    expect((within(form).getByLabelText("Largest gap to fill") as HTMLInputElement).value).toBe("6h");
    expect((within(form).getByLabelText("Reason") as HTMLTextAreaElement).value).toBe("modem down, see ticket 4711");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(1));
    expect(fake.proposals[0]).toEqual({
      method: "impute.linear",
      params: { max_gap_ns: String(6 * H) },
      from: String(T0 + 30 * H),
      to: String(T0 + 33 * H),
      reason: "modem down, see ticket 4711",
      finding_id: FINDING_ID,
    });

    // Any other refusal is said as it is.
    fake.onDecide = () => json({ detail: "not_computed" }, 409);
    await user.click(await within(section).findByRole("button", { name: /Version 1/ }));
    await user.click(await within(section).findByRole("button", { name: "Approve" }));
    expect((await within(section).findByRole("alert")).textContent).toBe("Could not decide it: This correction is no longer waiting for a decision.");
    expect(within(section).queryByRole("button", { name: "Propose again" })).toBeNull();
  });

  it("shows a viewer the list and no form or decision buttons", async () => {
    const approved = correction({
      id: "c0000000-0000-4000-8000-000000000002",
      version: 2,
      status: "approved",
      decided_by: { id: "u2", name: "Ben" },
      decided_at: "2026-01-04T09:00:00Z",
      decision_note: "fine",
    });
    const fake = backend({ role: "viewer", corrections: [approved, correction()] });
    const { user, section } = await page(fake);
    const list = await within(section).findByRole("list", { name: "Corrections of this series" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(within(section).queryByRole("button", { name: "Correct a window" })).toBeNull();
    expect(within(section).queryByRole("form")).toBeNull();
    expect(screen.getByRole("group", { name: "Layer" })).toBeTruthy();

    await user.click(within(section).getByRole("button", { name: /Version 1/ }));
    const item = within(section).getAllByRole("listitem")[1]!;
    expect(await within(item).findByText("modem down, see ticket 4711")).toBeTruthy();
    expect(within(item).getByText("An editor of the workspace approves or rejects it.")).toBeTruthy();
    for (const name of ["Approve", "Reject", "Propose again"]) expect(within(section).queryByRole("button", { name })).toBeNull();
    // The preview is the editors'.
    expect(fake.previews).toHaveLength(0);

    await user.click(within(section).getByRole("button", { name: /Version 2/ }));
    const decided = within(section).getAllByRole("listitem")[0]!;
    expect(await within(decided).findByText(/by Ben/)).toBeTruthy();
    expect(within(decided).getByText(/Note: fine/)).toBeTruthy();

    // No "Correct this window" on a finding, and a drag still zooms.
    await user.click(await screen.findByRole("button", { name: /gap of 3 h/ }));
    await waitFor(() => expect(screen.getByRole("button", { name: /gap of 3 h/ }).getAttribute("aria-current")).toBe("true"));
    expect(screen.queryByRole("button", { name: "Correct this window" })).toBeNull();
    expect(END).toBeGreaterThan(T0);
  });
});
