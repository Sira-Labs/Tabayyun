import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { dialogs } from "../pages/admin/ui";
import { bySeries } from "../pages/findings/Suggestions";
import type { ThresholdSuggestion } from "../suggestions";
import { SID, SUITE, suggestion, valued } from "./correctionsFake";
import { json, renderApp, stubFetch } from "./helpers";
import { asRole } from "./sourcesFake";

afterEach(() => vi.restoreAllMocks());

const OTHER = "5e7a1c2b-0000-4000-8000-000000000009";
const PUMP = suggestion({ id: "d0000000-0000-4000-8000-000000000009", series_id: OTHER, series_name: "Pump 7" });

/** A fake of the workspace's suggestion routes: the open ones in pages of `size`. */
function backend(items: ThresholdSuggestion[], { role = "editor", size = 50 }: { role?: "viewer" | "editor"; size?: number } = {}) {
  const state = {
    items,
    lists: [] as URLSearchParams[],
    sent: [] as { url: string; body: unknown }[],
    refuse: null as Response | null,
    fail: false,
  };
  stubFetch((url, init) => {
    const [path = "", query = ""] = url.split("?");
    const method = init?.method ?? "GET";
    if (path === "/api/threshold-suggestions" && method === "GET") {
      const q = new URLSearchParams(query);
      state.lists.push(q);
      if (state.fail) return json({ detail: "boom" }, 500);
      const from = Number(q.get("cursor") ?? 0);
      const next = from + size < state.items.length ? String(from + size) : null;
      return { items: state.items.slice(from, from + size), next_cursor: next };
    }
    const decided = /^\/api\/threshold-suggestions\/([^/]+)\/(dismiss|accept)$/.exec(path);
    if (decided && method === "POST") {
      const [, id = "", decision] = decided;
      state.sent.push({ url: path, body: JSON.parse(String(init?.body ?? "null")) as unknown });
      if (state.refuse) return state.refuse.clone();
      const found = state.items.find((s) => s.id === id);
      if (!found) return json({ detail: "not found" }, 404);
      state.items = state.items.filter((s) => s.id !== id);
      return { ...found, status: decision === "accept" ? "accepted" : "dismissed", acceptable: false };
    }
    throw new Error(`unexpected ${method} ${url}`);
  }, asRole(role));
  return state;
}

describe("findings.suggestions", () => {
  it("groups suggestions by series in the order of the list", () => {
    const groups = bySeries([valued(), PUMP, suggestion()]);
    expect(groups.map((g) => [g.name, g.items.map((s) => s.check_id)])).toEqual([
      ["F-12", ["tby.spikes", "tby.flatline"]],
      ["Pump 7", ["tby.flatline"]],
    ]);
    expect(bySeries([suggestion({ series_name: null })])[0]?.name).toBe(SID);
  });

  it("lists the workspace's open suggestions by series with value and effect", async () => {
    const fake = backend([valued(), PUMP, suggestion()]);
    renderApp("/findings/suggestions");
    expect(await screen.findByRole("heading", { level: 1, name: "Suggestions" })).toBeTruthy();
    const feeder = await screen.findByRole("region", { name: "Suggestions for F-12" });
    const pump = screen.getByRole("region", { name: "Suggestions for Pump 7" });
    expect(Object.fromEntries(fake.lists[0]!)).toEqual({ status: "open", limit: "50" });
    expect(within(feeder).getByRole("link", { name: "F-12" }).getAttribute("href")).toBe(`/series/${SID}`);
    expect(within(pump).getByRole("link", { name: "Pump 7" }).getAttribute("href")).toBe(`/series/${OTHER}`);
    const lines = within(feeder).getAllByRole("listitem");
    expect(lines.map((l) => l.querySelector(".font-mono")?.textContent)).toEqual(["tby.spikes", "tby.flatline"]);
    expect(within(lines[0]!).getByTestId("suggested-change").textContent).toContain("Change t from 5 to 6.3 for this series in the suite Plant, hourly: it silences 4 of its 9 findings");
    expect(within(pump).getByText("3 false positives and 1 rejected correction in 90 days, 0 approved corrections")).toBeTruthy();
    // The buttons say which series they are about.
    expect(within(feeder).getByRole("button", { name: "Accept tby.spikes for F-12" })).toBeTruthy();
    expect(within(feeder).getByRole("button", { name: "Dismiss tby.flatline for F-12" })).toBeTruthy();
    expect(within(pump).getByRole("button", { name: "Dismiss tby.flatline for Pump 7" })).toBeTruthy();
    expect(within(pump).queryByRole("button", { name: /^Accept/ })).toBeNull();
    expect(screen.getByRole("link", { name: "Back to the findings" }).getAttribute("href")).toBe("/findings");
  });

  it("accepts with the confirmation and dismisses, and the line leaves the page", async () => {
    const fake = backend([valued(), PUMP]);
    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    const user = userEvent.setup();
    renderApp("/findings/suggestions");
    const feeder = await screen.findByRole("region", { name: "Suggestions for F-12" });
    await user.click(within(feeder).getByRole("button", { name: "Accept tby.spikes for F-12" }));
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('Add a rule to the suite "Plant, hourly"? It sets t of tby.spikes to 6.3 for the series "F-12" only'));
    await waitFor(() => expect(fake.sent).toEqual([{ url: `/api/threshold-suggestions/${valued().id}/accept`, body: { suite_id: SUITE.id, param: "t", current_value: 5, suggested_value: 6.3, note: null } }]));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Suggestions for F-12" })).toBeNull());
    expect(screen.getByRole("status").textContent).toBe('Accepted the suggestion for tby.spikes: the suite "Plant, hourly" has a rule for this series. The next run uses it.');

    const pump = screen.getByRole("region", { name: "Suggestions for Pump 7" });
    await user.type(within(pump).getByLabelText("Note (optional)"), "known");
    await user.click(within(pump).getByRole("button", { name: "Dismiss tby.flatline for Pump 7" }));
    await waitFor(() => expect(fake.sent[1]).toEqual({ url: `/api/threshold-suggestions/${PUMP.id}/dismiss`, body: { note: "known" } }));
    expect(await screen.findByText("No open suggestions in this workspace.")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toBe("Dismissed the suggestion for tby.flatline.");
  });

  it("says why an accept was refused and keeps the line", async () => {
    const fake = backend([valued()]);
    fake.refuse = json({ detail: "stale" }, 409);
    vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    const user = userEvent.setup();
    renderApp("/findings/suggestions");
    const feeder = await screen.findByRole("region", { name: "Suggestions for F-12" });
    await user.click(within(feeder).getByRole("button", { name: "Accept tby.spikes for F-12" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(
      /^Could not accept the suggestion for tby\.spikes on F-12: The suggestion or its suite changed since this page read it, so nothing was written\./,
    );
    await waitFor(() => expect(fake.lists.length).toBeGreaterThan(1));
    expect(within(feeder).getByRole("button", { name: "Accept tby.spikes for F-12" })).toBeTruthy();
  });

  it("loads more pages on request", async () => {
    const many = [1, 2, 3].map((n) => suggestion({ id: `d0000000-0000-4000-8000-00000000010${n}`, series_id: `s-${n}`, series_name: `Meter ${n}` }));
    const fake = backend(many, { size: 2 });
    const user = userEvent.setup();
    renderApp("/findings/suggestions");
    await screen.findByRole("region", { name: "Suggestions for Meter 2" });
    expect(screen.queryByRole("region", { name: "Suggestions for Meter 3" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("region", { name: "Suggestions for Meter 3" });
    expect(fake.lists[1]?.get("cursor")).toBe("2");
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("shows a viewer the list without buttons, says when there is none, and when it cannot be read", async () => {
    backend([valued()], { role: "viewer" });
    const first = renderApp("/findings/suggestions");
    const feeder = await screen.findByRole("region", { name: "Suggestions for F-12" });
    expect(within(feeder).queryByRole("button")).toBeNull();
    expect(within(feeder).queryByLabelText("Note (optional)")).toBeNull();
    first.unmount();

    backend([]);
    const second = renderApp("/findings/suggestions");
    expect(await screen.findByText("No open suggestions in this workspace.")).toBeTruthy();
    second.unmount();

    const broken = backend([]);
    broken.fail = true;
    renderApp("/findings/suggestions");
    expect((await screen.findByRole("alert")).textContent).toMatch(/^Could not load the suggestions: /);
    expect(screen.queryByText("No open suggestions in this workspace.")).toBeNull();
  });

  it("keeps a refusal when somebody else decided the suggestion, with its series and check", async () => {
    const fake = backend([valued(), PUMP]);
    fake.refuse = json({ detail: "not_open" }, 409);
    vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    const user = userEvent.setup();
    renderApp("/findings/suggestions");
    const feeder = await screen.findByRole("region", { name: "Suggestions for F-12" });
    // The list read after the refusal no longer has it.
    fake.items = [PUMP];
    await user.click(within(feeder).getByRole("button", { name: "Accept tby.spikes for F-12" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Suggestions for F-12" })).toBeNull());
    expect(screen.getByRole("alert").textContent).toBe("Could not accept the suggestion for tby.spikes on F-12: This suggestion was already dismissed or accepted.");

    // A refused dismissal replaces it; a decision that works takes it away.
    const pump = screen.getByRole("region", { name: "Suggestions for Pump 7" });
    await user.click(within(pump).getByRole("button", { name: "Dismiss tby.flatline for Pump 7" }));
    await waitFor(() =>
      expect(screen.getByRole("alert").textContent).toBe("Could not dismiss the suggestion for tby.flatline on Pump 7: This suggestion was already dismissed or accepted."),
    );
    fake.refuse = null;
    await user.click(within(screen.getByRole("region", { name: "Suggestions for Pump 7" })).getByRole("button", { name: "Dismiss tby.flatline for Pump 7" }));
    expect(await screen.findByText("No open suggestions in this workspace.")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
