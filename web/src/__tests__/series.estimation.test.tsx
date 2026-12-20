import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { STALE_TEXT, correctionPolling, localSeconds, rescorePolling } from "../corrections";
import { ESTIMATION_PRESETS, FINDING_ID, H, SID, T0, backend, correction, type Fake } from "./correctionsFake";
import { json, renderApp } from "./helpers";

// jsdom has no canvas: the uPlot wrapper is replaced, as in series.corrections.test.tsx.
const plots = vi.hoisted(() => [] as { opts: Record<string, unknown>; data: unknown }[]);
vi.mock("../components/chart/uplot", () => ({
  createPlot: (opts: Record<string, unknown>, data: unknown) => {
    plots.push({ opts, data });
    return { setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") };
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

async function page(fake: Fake) {
  const user = userEvent.setup();
  const view = renderApp(`/series/${SID}`);
  await screen.findByTestId("series-chart");
  const section = await screen.findByRole("region", { name: "Corrections" });
  await waitFor(() => expect(fake.lists).toBeGreaterThan(0));
  return { user, section, ...view };
}

async function openForm(user: ReturnType<typeof userEvent.setup>, section: HTMLElement) {
  await user.click(await within(section).findByRole("button", { name: "Correct a window" }));
  return within(section).getByRole("form", { name: "Correct a window" });
}

const setWindow = (form: HTMLElement, from: number, to: number) => {
  fireEvent.change(within(form).getByLabelText("From"), { target: { value: localSeconds(from) } });
  fireEvent.change(within(form).getByLabelText("To"), { target: { value: localSeconds(to) } });
};

/** A correction proposed with the AEMO preset, as the API returns it (spec 057). */
const presetCorrection = (overrides: Parameters<typeof correction>[0] = {}) =>
  correction({
    id: "c0000000-0000-4000-8000-000000000009",
    version: 2,
    status: "computed",
    method: "impute.precedence",
    params: { steps: [{ method: "impute.linear", max_gap_ns: String(2 * H) }, { method: "impute.zero" }] },
    substitution: { preset: "aemo", codes: ["17", "19"] },
    ...overrides,
  });

describe("series.estimation (spec 063)", () => {
  it("offers the presets with their steps and sends a preset instead of a method", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    const form = await openForm(user, section);

    const select = within(form).getByLabelText("Estimation preset") as HTMLSelectElement;
    expect([...select.options].map((o) => o.textContent)).toEqual([
      "None — choose a repair",
      "UBP — NAESB UBP (Unbundled Metering) guideline, estimation",
      "AEMO — AEMO Metrology Procedure Part B §10.4 (substitution types)",
    ]);
    // Without a preset the repair select and its fields are there.
    expect((within(form).getByLabelText("Repair") as HTMLSelectElement).value).toBe("impute.linear");
    fireEvent.change(within(form).getByLabelText("Largest gap to fill"), { target: { value: "6h" } });

    await user.selectOptions(select, "aemo");
    expect(within(form).queryByLabelText("Repair")).toBeNull();
    expect(within(form).queryByLabelText("Largest gap to fill")).toBeNull();
    expect(within(form).getByText(ESTIMATION_PRESETS[1]!.summary)).toBeTruthy();
    const steps = within(form).getByRole("list", { name: "Preset steps" });
    expect(within(steps).getAllByRole("listitem")).toHaveLength(5);
    expect(steps.textContent).toContain("Fill gaps on a straight line (gaps up to 2h)");
    expect(steps.textContent).toContain("code 17");
    expect(steps.textContent).toContain("AEMO Metrology Part B: substitution type 17, linear interpolation ≤ 2 h");
    expect(steps.textContent).toContain("Fill gaps from the same date in earlier years (1 year back)");
    expect(steps.textContent).toContain("code 51");
    expect(steps.textContent).toContain("Fill gaps with zero");
    // "None — choose a repair" brings the repair select and its fields back as they were.
    await user.selectOptions(select, "");
    expect((within(form).getByLabelText("Repair") as HTMLSelectElement).value).toBe("impute.linear");
    expect((within(form).getByLabelText("Largest gap to fill") as HTMLInputElement).value).toBe("6h");
    await user.selectOptions(select, "aemo");

    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "AEMO substitution");
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    await within(form).findByTestId("correction-preview");
    expect(fake.previews[0]).toEqual({ preset: "aemo", from: String(T0), to: String(T0 + 4 * H), width: 1200 });
    expect(fake.previews[0]).not.toHaveProperty("method");
    expect(fake.previews[0]).not.toHaveProperty("params");

    fake.onPropose = () => json(presetCorrection({ status: "proposed", stats: null, computed_at: null, substitution: { preset: "aemo", codes: [] } }), 201);
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(1));
    expect(fake.proposals[0]).toEqual({
      preset: "aemo",
      from: String(T0),
      to: String(T0 + 4 * H),
      reason: "AEMO substitution",
      finding_id: null,
    });
  });

  it("offers the two new methods with their fields and lists them in words", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    let form = await openForm(user, section);
    const repair = within(form).getByLabelText("Repair");

    await user.selectOptions(repair, "Fill gaps with zero");
    expect(within(form).queryByLabelText("Years back")).toBeNull();
    expect(within(form).queryByLabelText("Largest gap to fill")).toBeNull();
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "meter offline");
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    await within(form).findByTestId("correction-preview");
    expect(fake.previews[0]).toEqual({ method: "impute.zero", params: {}, from: String(T0), to: String(T0 + 4 * H), width: 1200 });
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(1));
    expect(fake.proposals[0]).toMatchObject({ method: "impute.zero", params: {} });
    await waitFor(() => expect(within(section).queryByRole("form")).toBeNull());
    expect(within(section).getByText("Fill gaps with zero")).toBeTruthy();

    form = await openForm(user, section);
    await user.selectOptions(within(form).getByLabelText("Repair"), "Fill gaps from the same date in earlier years");
    const years = within(form).getByLabelText("Years back") as HTMLInputElement;
    expect(years.value).toBe("1");
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "last year's day");
    fireEvent.change(years, { target: { value: "5" } });
    fireEvent.blur(years);
    expect(within(form).getByRole("alert").textContent).toBe("Enter a whole number from 1 to 4.");
    expect(within(form).getByRole("button", { name: "Propose" })).toHaveProperty("disabled", true);
    fireEvent.change(years, { target: { value: "2" } });
    expect(within(form).queryByRole("alert")).toBeNull();
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(2));
    expect(fake.proposals[1]).toMatchObject({ method: "impute.previous_year", params: { years: 2 } });
    await waitFor(() => expect(within(section).queryByRole("form")).toBeNull());
    expect(within(section).getByText("Fill gaps from the same date in earlier years (2 years back)")).toBeTruthy();
  });

  it("shows the substitution in the list and the detail, previews with the preset and proposes again", async () => {
    const computed = presetCorrection();
    const proposed = presetCorrection({
      id: "c0000000-0000-4000-8000-000000000010",
      version: 3,
      status: "proposed",
      stats: null,
      computed_at: null,
      substitution: { preset: "aemo", codes: [] },
    });
    const fake = backend({ corrections: [proposed, computed] });
    const { user, section, unmount } = await page(fake);
    const list = await within(section).findByRole("list", { name: "Corrections of this series" });
    const rows = within(list).getAllByRole("listitem");
    expect(within(rows[0]!).getByText("AEMO preset")).toBeTruthy();
    expect(within(rows[1]!).getByText("AEMO preset, codes 17, 19")).toBeTruthy();
    expect(within(list).queryByText(/impute\.precedence/)).toBeNull();

    await user.click(within(rows[1]!).getByRole("button", { name: /Version 2/ }));
    const item = within(list).getAllByRole("listitem")[1]!;
    expect(within(item).getByText("Substitution")).toBeTruthy();
    expect(within(item).getAllByText("AEMO preset, codes 17, 19").length).toBe(2);
    // A stored preset correction previews with its preset.
    await within(item).findByTestId("correction-preview");
    expect(fake.previews[0]).toEqual({
      preset: "aemo",
      from: String(T0 + 30 * H),
      to: String(T0 + 33 * H),
      width: 1200,
    });

    // "Propose again" fills the form with the preset, its reason and its finding.
    unmount();
    const stale = presetCorrection({ finding_id: FINDING_ID, reason: "AEMO substitution" });
    const second = backend({ corrections: [stale] });
    second.onDecide = () => json({ detail: "stale" }, 409);
    renderApp(`/series/${SID}`);
    const area = await screen.findByRole("region", { name: "Corrections" });
    await waitFor(() => expect(second.lists).toBeGreaterThan(0));
    const row = await within(area).findByRole("button", { name: /Version 2/ });
    await user.click(row);
    await user.click(await within(area).findByRole("button", { name: "Approve" }));
    expect((await within(area).findByRole("alert")).textContent).toBe(STALE_TEXT);
    await user.click(within(area).getByRole("button", { name: "Propose again" }));
    const form = within(area).getByRole("form", { name: "Correct a window" });
    expect((within(form).getByLabelText("Estimation preset") as HTMLSelectElement).value).toBe("aemo");
    expect(within(form).queryByLabelText("Repair")).toBeNull();
    expect((within(form).getByLabelText("Reason") as HTMLTextAreaElement).value).toBe("AEMO substitution");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(second.proposals).toHaveLength(1));
    expect(second.proposals[0]).toEqual({
      preset: "aemo",
      from: String(T0 + 30 * H),
      to: String(T0 + 33 * H),
      reason: "AEMO substitution",
      finding_id: FINDING_ID,
    });
  });

  it("leaves the form usable and names the id when the presets cannot be loaded", async () => {
    const fake = backend({ corrections: [presetCorrection()] });
    fake.onPresets = () => json({ detail: "boom" }, 500);
    const { user, section } = await page(fake);
    const list = await within(section).findByRole("list", { name: "Corrections of this series" });
    expect(within(list).getByText("aemo preset, codes 17, 19")).toBeTruthy();

    const form = await openForm(user, section);
    expect((await within(form).findByRole("alert")).textContent).toMatch(/Could not load the estimation presets: boom/);
    expect(within(form).queryByLabelText("Estimation preset")).toBeNull();
    expect(within(form).getByLabelText("Repair")).toBeTruthy();
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "meter offline");
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(fake.proposals).toHaveLength(1));
    expect(fake.proposals[0]).toMatchObject({ method: "impute.linear", params: {} });
  });

  it("keeps a chosen preset visible by its id and lets None clear it without the presets", async () => {
    const stale = presetCorrection({ finding_id: FINDING_ID, reason: "AEMO substitution" });
    const fake = backend({ corrections: [stale] });
    fake.onPresets = () => json({ detail: "boom" }, 500);
    fake.onDecide = () => json({ detail: "stale" }, 409);
    const { user, section } = await page(fake);
    await user.click(await within(section).findByRole("button", { name: /Version 2/ }));
    await user.click(await within(section).findByRole("button", { name: "Approve" }));
    await within(section).findByText(STALE_TEXT);
    await user.click(within(section).getByRole("button", { name: "Propose again" }));
    const form = within(section).getByRole("form", { name: "Correct a window" });
    const select = within(form).getByLabelText("Estimation preset") as HTMLSelectElement;
    expect(select.value).toBe("aemo");
    expect([...select.options].map((o) => o.textContent)).toEqual(["None — choose a repair", "aemo"]);
    expect(within(form).queryByLabelText("Repair")).toBeNull();
    // None clears the preset even though the list did not load: the repair fields return.
    await user.selectOptions(select, "");
    expect(within(form).getByLabelText("Repair")).toBeTruthy();
    expect(within(form).queryByLabelText("Estimation preset")).toBeNull();
  });

  it("shows a 422 that names the preset at the preset select", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    const form = await openForm(user, section);
    await user.selectOptions(within(form).getByLabelText("Estimation preset"), "aemo");
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "AEMO substitution");
    fake.onPropose = () => json({ detail: "unknown preset; known presets: ubp, aemo" }, 422);
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    const alert = await within(form).findByRole("alert");
    expect(alert.textContent).toBe("unknown preset; known presets: ubp, aemo");
    expect(alert.id).toBe("correction-preset-error");
  });

  it("shows a 422 about a preset's step at the preset select, for preview and proposal", async () => {
    const fake = backend();
    const { user, section } = await page(fake);
    const form = await openForm(user, section);
    await user.selectOptions(within(form).getByLabelText("Estimation preset"), "aemo");
    setWindow(form, T0, T0 + 4 * H);
    await user.type(within(form).getByLabelText("Reason"), "AEMO substitution");
    // The message names no field: it goes to the preset select, not to the hidden Repair.
    const stepError = "impute.like_day needs the series' sampling interval";
    const proposalError = "impute.like_day has no like day within 52 weeks";
    expect(within(form).queryByLabelText("Repair")).toBeNull();
    fake.onPreview = () => json({ detail: stepError }, 422);
    await user.click(within(form).getByRole("button", { name: "Preview" }));
    const preview = await within(form).findByRole("alert");
    expect(preview.textContent).toBe(stepError);
    expect(preview.id).toBe("correction-preset-error");

    fake.onPropose = () => json({ detail: proposalError }, 422);
    await user.click(within(form).getByRole("button", { name: "Propose" }));
    await waitFor(() => expect(within(form).getByRole("alert").textContent).toBe(proposalError));
    expect(within(form).getByRole("alert").id).toBe("correction-preset-error");
  });
});
