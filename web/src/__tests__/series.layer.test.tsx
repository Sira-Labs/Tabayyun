import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { END, H, SID, T0, backend, correction, type Fake } from "./correctionsFake";
import { renderApp } from "./helpers";

// jsdom has no canvas: the uPlot wrapper is replaced, and what the page hands it is recorded.
const plots = vi.hoisted(() => [] as { data: unknown; setData: ReturnType<typeof vi.fn> }[]);
vi.mock("../components/chart/uplot", () => ({
  createPlot: (_opts: unknown, data: unknown) => {
    const setData = vi.fn();
    plots.push({ data, setData });
    return { setData, redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") };
  },
}));

beforeEach(() => {
  plots.length = 0;
});

const SCORE = { overall: 94, computed_at: "2026-01-04T09:00:02Z", version: 3, raw: { overall: 61 } };

async function page(fake: Fake, path = `/series/${SID}`) {
  const user = userEvent.setup();
  const view = renderApp(path);
  await screen.findByTestId("series-chart");
  await waitFor(() => expect(plots.length).toBeGreaterThan(0));
  await waitFor(() => expect(fake.lists).toBeGreaterThan(0));
  return { user, ...view };
}

describe("series.layer", () => {
  it("shows one score and no switch without a corrected layer", async () => {
    const fake = backend();
    await page(fake);
    const header = screen.getByRole("heading", { name: "F-12" }).closest("header")!;
    expect(within(header).getByText("61.0")).toBeTruthy();
    expect(within(header).queryByText(/corrected/)).toBeNull();
    expect(screen.queryByRole("group", { name: "Layer" })).toBeNull();
    expect(screen.getByTestId("chart-layer").textContent).toBe("Raw layer");
    expect(fake.charts[0]!.has("layer")).toBe(false);
    expect(fake.profiles[0]!.toString()).toBe("");
  });

  it("shows the score pair when the series has a corrected score", async () => {
    const fake = backend();
    // The pair is the corrected layer's score and the raw layer scored the same way.
    fake.series = { ...fake.series, latest_score: { overall: 58.2, computed_at: "2026-01-05T00:00:00Z" }, corrected_score: SCORE };
    await page(fake);
    const pair = await screen.findByTitle("Raw and corrected layer scored with the same checks, version 3");
    expect(pair.textContent!.replace(/\s+/g, " ")).toBe("61.0 →to 94.0 corrected");
    expect(within(pair).getByText("→").getAttribute("aria-hidden")).toBe("true");
  });

  it("switches the chart and the profile to the corrected layer, in the URL", async () => {
    const fake = backend();
    fake.series = { ...fake.series, corrected_score: SCORE };
    const { user, router } = await page(fake);
    const group = await screen.findByRole("group", { name: "Layer" });
    const raw = within(group).getByRole("button", { name: "Raw" });
    const corrected = within(group).getByRole("button", { name: "Corrected" });
    expect([raw.getAttribute("aria-pressed"), corrected.getAttribute("aria-pressed")]).toEqual(["true", "false"]);

    await user.click(corrected);
    await waitFor(() => expect(router.state.location.search).toEqual({ layer: "corrected@latest" }));
    await waitFor(() => expect(fake.charts.at(-1)!.get("layer")).toBe("corrected@latest"));
    await waitFor(() => expect(fake.profiles.at(-1)!.toString()).toBe("layer=corrected%40latest"));
    expect([raw.getAttribute("aria-pressed"), corrected.getAttribute("aria-pressed")]).toEqual(["false", "true"]);
    await waitFor(() => expect(screen.getByTestId("chart-layer").textContent).toBe("Corrected layer, version 3"));
    await waitFor(() => expect(plots[0]!.setData.mock.calls.at(-1)![0]).toEqual([[T0 / 1e9, T0 / 1e9 + 3600], [60, 61]]));
    expect(await within(screen.getByRole("region", { name: "Profile" })).findByText(/^Corrected layer, /)).toBeTruthy();

    // The layer stays across presets, keys and back.
    await user.click(screen.getByRole("button", { name: "1 d" }));
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ from: String(END - 24 * H), to: String(END), layer: "corrected@latest" }),
    );
    await waitFor(() => expect(fake.charts.at(-1)!.toString()).toBe(`from=${END - 24 * H}&to=${END}&width_px=1200&layer=corrected%40latest`));
    screen.getByTestId("series-chart").focus();
    await user.keyboard("{ArrowLeft}");
    await waitFor(() => expect(router.state.location.search).toMatchObject({ from: String(END - 36 * H), layer: "corrected@latest" }));
    await user.click(screen.getByRole("button", { name: "Back" }));
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ from: String(END - 24 * H), to: String(END), layer: "corrected@latest" }),
    );

    // Back to raw: the key leaves the URL, the range stays.
    await user.click(raw);
    await waitFor(() => expect(router.state.location.search).toEqual({ from: String(END - 24 * H), to: String(END) }));
    await waitFor(() => expect(fake.charts.at(-1)!.has("layer")).toBe(false));
    await waitFor(() => expect(screen.getByTestId("chart-layer").textContent).toBe("Raw layer"));
  });

  it("reads the layer from the URL and offers the switch for an approved correction", async () => {
    const fake = backend({ role: "viewer", corrections: [correction({ status: "approved", decided_at: "2026-01-04T09:00:00Z" })] });
    await page(fake, `/series/${SID}?layer=corrected@latest`);
    expect(fake.charts[0]!.toString()).toBe("width_px=1200&layer=corrected%40latest");
    expect(fake.profiles[0]!.get("layer")).toBe("corrected@latest");
    const group = screen.getByRole("group", { name: "Layer" });
    expect(within(group).getByRole("button", { name: "Corrected" }).getAttribute("aria-pressed")).toBe("true");
  });

  it("offers the switch for an approved correction before its score is there", async () => {
    const fake = backend({ corrections: [correction({ status: "approved", decided_at: "2026-01-04T09:00:00Z" })] });
    await page(fake);
    expect(await screen.findByRole("group", { name: "Layer" })).toBeTruthy();
    expect(fake.charts[0]!.has("layer")).toBe(false);
  });
});
