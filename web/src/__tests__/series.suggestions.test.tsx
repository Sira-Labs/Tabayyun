import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import { countsSentence, dismissErrorText } from "../suggestions";
import { SID, backend, suggestion, type Fake } from "./correctionsFake";
import { json, renderApp } from "./helpers";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

afterEach(() => vi.restoreAllMocks());

const NAME = /may be too sensitive on this series/;
const SPIKES = suggestion({
  id: "d0000000-0000-4000-8000-000000000002",
  check_id: "tby.spikes",
  evidence: { window_days: 30, false_positives: 1, rejected_corrections: 2, approved_corrections: 1, last_signal_at: null },
});

async function page(fake: Fake) {
  const user = userEvent.setup();
  const view = renderApp(`/series/${SID}`);
  await screen.findByTestId("series-chart");
  await waitFor(() => expect(fake.suggestionReads).toBeGreaterThan(0));
  return { user, ...view };
}

describe("series.suggestions", () => {
  it("says the counts in a sentence, singular and plural", () => {
    expect(countsSentence(suggestion().evidence)).toBe("3 false positives and 1 rejected correction in 90 days, 0 approved corrections");
    expect(countsSentence(SPIKES.evidence)).toBe("1 false positive and 2 rejected corrections in 30 days, 1 approved correction");
    expect(countsSentence({ window_days: 1, false_positives: 0, rejected_corrections: 0, approved_corrections: 2, last_signal_at: null })).toBe(
      "0 false positives and 0 rejected corrections in 1 day, 2 approved corrections",
    );
    expect(dismissErrorText(new ApiError(409, "not_open"))).toBe("This suggestion was already dismissed.");
    expect(dismissErrorText(new ApiError(403, "not allowed to write"))).toBe("Only editors of the workspace dismiss suggestions.");
  });

  it("shows a notice above the findings that names each check with its counts", async () => {
    const fake = backend({ suggestions: [suggestion(), SPIKES] });
    await page(fake);
    const notice = await screen.findByRole("region", { name: "Checks may be too sensitive on this series" });
    const lines = within(notice).getAllByRole("listitem");
    expect(lines.map((l) => l.querySelector(".font-mono")?.textContent)).toEqual(["tby.flatline", "tby.spikes"]);
    expect(within(lines[0]!).getByText("3 false positives and 1 rejected correction in 90 days, 0 approved corrections")).toBeTruthy();
    expect(within(lines[1]!).getByText("1 false positive and 2 rejected corrections in 30 days, 1 approved correction")).toBeTruthy();
    // Above the findings of the range.
    const findings = await screen.findByRole("region", { name: "Findings in this range" });
    expect(notice.compareDocumentPosition(findings) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("shows nothing when the series has no open suggestion", async () => {
    const fake = backend();
    await page(fake);
    await screen.findByRole("region", { name: "Findings in this range" });
    expect(screen.queryByRole("region", { name: NAME })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Dismiss/ })).toBeNull();
  });

  it("lets an editor dismiss a suggestion with an optional note", async () => {
    const fake = backend({ role: "editor", suggestions: [suggestion(), SPIKES] });
    const { user } = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    const [flat, spikes] = within(notice).getAllByRole("listitem");
    const note = within(flat!).getByLabelText("Note (optional)") as HTMLInputElement;
    expect(note.maxLength).toBe(500);
    await user.type(note, "  idles at night ");
    await user.click(within(flat!).getByRole("button", { name: "Dismiss tby.flatline" }));
    await waitFor(() => expect(fake.dismissals).toEqual([{ id: suggestion().id, body: { note: "idles at night" } }]));
    // The list is read again: one is left, and the dismissal is announced.
    await waitFor(() => expect(within(screen.getByRole("region", { name: NAME })).getAllByRole("listitem")).toHaveLength(1));
    expect(screen.getByRole("region", { name: "A check may be too sensitive on this series" }).textContent).toContain("tby.spikes");
    expect(screen.getByText("Dismissed the suggestion for tby.flatline.").getAttribute("role")).toBe("status");
    expect(spikes!.isConnected).toBe(true);

    // Without a note the body says so; when none is left the notice goes.
    await user.click(screen.getByRole("button", { name: "Dismiss tby.spikes" }));
    await waitFor(() => expect(fake.dismissals[1]).toEqual({ id: SPIKES.id, body: { note: null } }));
    await waitFor(() => expect(screen.queryByRole("region", { name: NAME })).toBeNull());
    expect(screen.getByText("Dismissed the suggestion for tby.spikes.").getAttribute("role")).toBe("status");
  });

  it("says why a dismissal was refused and reads the list again", async () => {
    const fake = backend({ suggestions: [suggestion()] });
    fake.onDismiss = () => json({ detail: "not_open" }, 409);
    const { user } = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    const reads = fake.suggestionReads;
    await user.click(within(notice).getByRole("button", { name: "Dismiss tby.flatline" }));
    expect((await within(notice).findByRole("alert")).textContent).toBe("Could not dismiss it: This suggestion was already dismissed.");
    await waitFor(() => expect(fake.suggestionReads).toBeGreaterThan(reads));
  });

  it("shows a viewer the notice without a Dismiss button", async () => {
    const fake = backend({ role: "viewer", suggestions: [suggestion()] });
    await page(fake);
    const notice = await screen.findByRole("region", { name: "A check may be too sensitive on this series" });
    expect(within(notice).getByText(/3 false positives and 1 rejected correction in 90 days/)).toBeTruthy();
    expect(within(notice).queryByRole("button")).toBeNull();
    expect(within(notice).queryByLabelText("Note (optional)")).toBeNull();
    expect(fake.dismissals).toEqual([]);
  });
});
