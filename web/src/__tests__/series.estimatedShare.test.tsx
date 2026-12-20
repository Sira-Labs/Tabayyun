import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { meteringGroupOf, shareText } from "../estimatedShare";
import {
  METER_ID,
  REGISTER_ID,
  SID,
  backend,
  estimatedShare,
  meteringGroup,
} from "./correctionsFake";
import { json, renderApp } from "./helpers";

// jsdom has no canvas: the uPlot wrapper is replaced, so that the page gets its chart.
const plots = vi.hoisted(() => [] as unknown[]);
vi.mock("../components/chart/uplot", () => ({
  createPlot: (_opts: unknown, data: unknown) => {
    plots.push(data);
    return { setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") };
  },
}));

beforeEach(() => {
  plots.length = 0;
});

async function page(path = `/series/${SID}`) {
  const user = userEvent.setup();
  const view = renderApp(path);
  await screen.findByTestId("series-chart");
  return { user, ...view };
}

describe("shareText", () => {
  it("gives zero, below a tenth, one decimal and whole percents", () => {
    expect(shareText(0)).toBe("0 %");
    expect(shareText(0.0004)).toBe("<0.1 %");
    expect(shareText(12 / 2976)).toBe("0.4 %");
    expect(shareText(0.1234)).toBe("12.3 %");
    expect(shareText(1)).toBe("100 %");
    expect(shareText(Number.NaN)).toBe("—");
  });
});

describe("meteringGroupOf", () => {
  it("finds the metering group whose interval member is the series, and no other", () => {
    const related = { id: "r1", name: "Pair", kind: "related", members: [{ series_id: SID, external_id: "x", role: "member" }] };
    const meter = meteringGroup();
    const other = meteringGroup({ id: "m2", members: [{ series_id: REGISTER_ID, external_id: "r", role: "interval" }] });
    expect(meteringGroupOf([related, meter, other], SID)?.id).toBe(METER_ID);
    // The register member is not the interval series; the related group is not a meter.
    expect(meteringGroupOf([related, other], SID)).toBeNull();
    expect(meteringGroupOf([related], SID)).toBeNull();
    expect(meteringGroupOf([], SID)).toBeNull();
  });
});

describe("EstimatedSharePanel", () => {
  it("shows the monthly share of a metering group's interval series", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    await page();
    const panel = await screen.findByRole("region", { name: "Estimated share" });
    expect(within(panel).getByText("Feeder 12 meter")).toBeTruthy();
    expect(within(panel).getByText(/2026 \(Europe\/Berlin\)/)).toBeTruthy();
    expect(within(panel).getByText("Raw layer")).toBeTruthy();
    const list = within(panel).getByRole("list", { name: "Monthly estimated share of Feeder 12 meter, 2026" });
    const lines = within(list).getAllByRole("listitem");
    expect(lines).toHaveLength(2);
    expect(within(lines[0]!).getByText("2026-01")).toBeTruthy();
    expect(within(lines[0]!).getByText("0.4 %")).toBeTruthy();
    expect(within(lines[0]!).getByText("12 of 2,976 intervals estimated")).toBeTruthy();
    expect(within(lines[1]!).getByText("2026-02")).toBeTruthy();
    expect(within(lines[1]!).getByText("0 %")).toBeTruthy();
    expect(within(lines[1]!).getByText("0 of 2,688 intervals estimated")).toBeTruthy();
    // The first share request names neither a year nor a layer: the API picks the current year.
    await waitFor(() => expect(fake.shareRequests).toHaveLength(1));
    expect(fake.shareRequests[0]!.group).toBe(METER_ID);
    expect([...fake.shareRequests[0]!.params.keys()]).toEqual([]);
    expect(fake.groupReads).toBeGreaterThan(0);
  });

  it("shows nothing for a series that is not the interval member of a metering group", async () => {
    const related = { id: "r1", name: "Pair", kind: "related", members: [{ series_id: SID, external_id: "feeder-12", role: "member" }] };
    // A metering group whose interval member is another series: this one is the register.
    const other = meteringGroup({
      members: [
        { series_id: REGISTER_ID, external_id: "feeder-12-reg", role: "interval" },
        { series_id: SID, external_id: "feeder-12", role: "register" },
      ],
    });
    const fake = backend({ groups: [related, other] });
    await page();
    await waitFor(() => expect(fake.groupReads).toBeGreaterThan(0));
    expect(screen.queryByRole("region", { name: "Estimated share" })).toBeNull();
    expect(fake.shareRequests).toEqual([]);
  });

  it("asks for the corrected layer when the page shows it", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    await page(`/series/${SID}?layer=corrected@latest`);
    const panel = await screen.findByRole("region", { name: "Estimated share" });
    await waitFor(() => expect(fake.shareRequests).toHaveLength(1));
    expect(fake.shareRequests[0]!.params.get("layer")).toBe("corrected@latest");
    expect(fake.shareRequests[0]!.params.has("year")).toBe(false);
    expect(await within(panel).findByText("Corrected layer, version 3")).toBeTruthy();
  });

  it("asks for the year before and after the one shown, and shows the year of the answer", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    const { user } = await page();
    const panel = await screen.findByRole("region", { name: "Estimated share" });
    await within(panel).findByText("2026-01");

    await user.click(within(panel).getByRole("button", { name: "Previous year" }));
    await waitFor(() => expect(fake.shareRequests).toHaveLength(2));
    expect(fake.shareRequests[1]!.params.get("year")).toBe("2025");
    expect(await within(panel).findByText(/2025 \(Europe\/Berlin\)/)).toBeTruthy();

    await user.click(within(panel).getByRole("button", { name: "Next year" }));
    await waitFor(() => expect(fake.shareRequests).toHaveLength(3));
    expect(fake.shareRequests[2]!.params.get("year")).toBe("2026");

    // An answer names its year: the panel shows that one, not the year that was asked for.
    fake.onShare = () => estimatedShare({ year: 2020, months: [] });
    await user.click(within(panel).getByRole("button", { name: "Next year" }));
    await waitFor(() => expect(fake.shareRequests).toHaveLength(4));
    expect(fake.shareRequests[3]!.params.get("year")).toBe("2027");
    expect(await within(panel).findByText(/2020 \(Europe\/Berlin\)/)).toBeTruthy();
  });

  it("says when the year has no data", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    fake.onShare = () => estimatedShare({ year: 2026, months: [] });
    await page();
    const panel = await screen.findByRole("region", { name: "Estimated share" });
    expect(await within(panel).findByText("No data of this series in 2026.")).toBeTruthy();
    expect(within(panel).queryByRole("list")).toBeNull();
  });

  it("shows the error of a failed share request and no list", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    fake.onShare = () => json({ detail: "window_too_large" }, 422);
    await page();
    const panel = await screen.findByRole("region", { name: "Estimated share" });
    expect(await within(panel).findByRole("alert")).toBeTruthy();
    expect(within(panel).getByText("Could not load the estimated share: window_too_large")).toBeTruthy();
    expect(within(panel).queryByRole("list")).toBeNull();
  });

  it("keeps the year shown and its buttons when a year click fails, and retries it", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    const { user } = await page();
    const panel = await screen.findByRole("region", { name: "Estimated share" });
    await within(panel).findByText("2026-01");

    // A year the API refuses (window_too_large): the error line shows, the year shown and
    // its control stay (spec 062, behaviour 6).
    fake.onShare = () => json({ detail: "window_too_large" }, 422);
    await user.click(within(panel).getByRole("button", { name: "Previous year" }));
    await waitFor(() => expect(fake.shareRequests).toHaveLength(2));
    expect(fake.shareRequests[1]!.params.get("year")).toBe("2025");
    const alert = await within(panel).findByRole("alert");
    expect(alert.textContent).toContain("window_too_large");
    expect(within(panel).getByText(/2026 \(Europe\/Berlin\)/)).toBeTruthy();
    expect(within(panel).getByRole("button", { name: "Previous year" })).toBeTruthy();
    expect(within(panel).getByRole("button", { name: "Next year" })).toBeTruthy();

    // The same button again retries the refused year; an answer brings that year in.
    fake.onShare = () => estimatedShare({ year: 2025, months: [] });
    await user.click(within(panel).getByRole("button", { name: "Previous year" }));
    await waitFor(() => expect(fake.shareRequests).toHaveLength(3));
    expect(fake.shareRequests[2]!.params.get("year")).toBe("2025");
    expect(await within(panel).findByText("No data of this series in 2025.")).toBeTruthy();
    expect(within(panel).queryByRole("alert")).toBeNull();
  });

  it("stops the year control at the years the API answers for", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    fake.onShare = () => estimatedShare({ year: 2199, months: [] });
    await page();
    const panel = await screen.findByRole("region", { name: "Estimated share" });
    await within(panel).findByText("No data of this series in 2199.");
    expect((within(panel).getByRole("button", { name: "Next year" }) as HTMLButtonElement).disabled).toBe(true);
    expect((within(panel).getByRole("button", { name: "Previous year" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("reads every page of the series' groups", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    const newer = meteringGroup({ id: "newer", name: "Newer group", members: [{ series_id: "other", external_id: "o", role: "interval" }] });
    let call = 0;
    fake.onGroups = () => {
      call += 1;
      // The metering group sits on the second page: the panel follows next_cursor.
      return call === 1 ? { items: [newer], next_cursor: "c1" } : { items: [meteringGroup()], next_cursor: null };
    };
    await page();
    const panel = await screen.findByRole("region", { name: "Estimated share" });
    expect(within(panel).getByText("Feeder 12 meter")).toBeTruthy();
    expect(call).toBe(2);
  });

  it("shows nothing when the groups cannot be read", async () => {
    const fake = backend({ groups: [meteringGroup()] });
    fake.onGroups = () => json({ detail: "boom" }, 500);
    await page();
    await waitFor(() => expect(fake.groupReads).toBeGreaterThan(0));
    expect(screen.queryByRole("region", { name: "Estimated share" })).toBeNull();
    expect(fake.shareRequests).toEqual([]);
  });
});
