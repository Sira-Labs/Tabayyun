import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { skippedLines } from "../pages/RunReport";
import { draftOf } from "../suiteParams";
import type { SuiteCheck } from "../suites";
import { json, renderApp, stubFetch } from "./helpers";
import { asRole } from "./sourcesFake";
import { CATALOGUE, DATASETS, DATASET_ID, PLUGIN_CHECK, SUITE_ID, VEE_PRESETS, bodyOf, suite } from "./suitesFake";

// Plugin checks in the suites pages (spec 046).

type Sent = { method: string; url: string; body: unknown };

const WITH_PLUGIN = [...CATALOGUE, PLUGIN_CHECK];

/** A stored plugin check of a suite, installed or not. */
function stored(installed: boolean): SuiteCheck {
  return {
    id: PLUGIN_CHECK.id,
    scope: "series",
    enabled: true,
    origin: "plugin",
    installed,
    params: { step: 5 },
    thresholds: installed
      ? [
          { param: "step", value: 5, source: "override", note: null },
          { param: "max_share", value: 0.8, source: "default", note: null },
          { param: "severity", value: "medium", source: "default", note: null },
        ]
      : [{ param: "step", value: 5, source: "override", note: null }],
  };
}

/** A fake backend; `catalogue` is what the server has installed. */
function backend(catalogue = WITH_PLUGIN, current = suite()) {
  const sent: Sent[] = [];
  const route = (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (url === "/api/checks/catalogue") return catalogue;
    if (url === "/api/datasets?limit=100") return DATASETS;
    if (url === "/api/suites/presets") return VEE_PRESETS;
    if (method !== "GET") {
      sent.push({ method, url, body: bodyOf(init) });
      return json(current, method === "POST" ? 201 : 200);
    }
    if (url === `/api/suites/${SUITE_ID}`) return current;
    if (url.startsWith("/api/runs?")) return { items: [], next_cursor: null };
    throw new Error(`unexpected ${method} ${url}`);
  };
  return { route, sent };
}

const group = (id: string) => within(screen.getByRole("group", { name: id }));

describe("suites.plugins (form)", () => {
  it("shows a plugin check with its mark and summary, off until it is added by hand", async () => {
    const { route, sent } = backend();
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp("/suites/new");
    await user.type(await screen.findByLabelText("Name"), "With a plugin");
    await user.selectOptions(screen.getByLabelText("Dataset"), DATASET_ID);

    const plugin = group(PLUGIN_CHECK.id);
    expect(plugin.getByText("plugin")).toBeTruthy();
    expect(plugin.getByText("plugin").getAttribute("title")).toBe("Example checks 1.0.0");
    expect(plugin.getByText(/Flags windows where most values are whole multiples of a step\./)).toBeTruthy();
    expect(plugin.getByText(/Its findings count on plausibility\./)).toBeTruthy();
    // Built-in checks carry no mark.
    expect(group("spike").queryByText("plugin")).toBeNull();

    // A new suite runs the built-in checks; the plugin's is switched on by hand.
    const toggle = screen.getByRole("switch", { name: `Run ${PLUGIN_CHECK.id}` }) as HTMLInputElement;
    expect(toggle.checked).toBe(false);
    expect((screen.getByRole("switch", { name: "Run spike" }) as HTMLInputElement).checked).toBe(true);
    expect(plugin.queryByLabelText(`${PLUGIN_CHECK.id}: step`)).toBeNull();
    await user.click(toggle);
    const step = plugin.getByLabelText(`${PLUGIN_CHECK.id}: step`) as HTMLInputElement;
    expect(step.placeholder).toBe("1");
    expect((plugin.getByLabelText(`${PLUGIN_CHECK.id}: severity`) as HTMLInputElement).placeholder).toBe("medium");
    await user.type(step, "0.5");

    await user.click(screen.getByRole("button", { name: "Create suite" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect((sent[0]?.body as { checks: unknown[] }).checks).toEqual([
      ...CATALOGUE.map((c) => ({ id: c.id, enabled: true, params: {} })),
      { id: PLUGIN_CHECK.id, enabled: true, params: { step: 0.5 } },
    ]);
  });

  it("leaves plugin checks off in a new suite's draft and keeps a stored one's state", () => {
    expect(draftOf(WITH_PLUGIN, null)[PLUGIN_CHECK.id]?.enabled).toBe(false);
    expect(draftOf(WITH_PLUGIN, null)["spike"]?.enabled).toBe(true);
    const draft = draftOf(WITH_PLUGIN, [{ id: PLUGIN_CHECK.id, enabled: true, params: { step: 5 } }]);
    expect(draft[PLUGIN_CHECK.id]).toEqual({ enabled: true, values: { step: "5", max_share: "", severity: "" }, pinned: [] });
  });

  it("says that a plugin check is no longer installed, and saving removes it", async () => {
    const current = suite({ checks: [...suite().checks, stored(false)] });
    // The server no longer has the plugin: its check is not in the catalogue.
    const { route, sent } = backend(CATALOGUE, current);
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp(`/suites/${SUITE_ID}/edit`);
    const note = await screen.findByRole("status");
    expect(note.textContent).toContain("This suite names a plugin check that is no longer installed on this server");
    expect(note.textContent).toContain(PLUGIN_CHECK.id);
    expect(note.textContent).toContain("saving this form removes it from the suite");
    expect(screen.queryByRole("group", { name: PLUGIN_CHECK.id })).toBeNull();

    await user.click(screen.getByRole("button", { name: "Save suite" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    const body = sent[0]?.body as { checks: { id: string }[] };
    expect(body.checks.map((c) => c.id)).toEqual(["spike", "range", "drift"]);
  });

  it("shows no such note while every check is installed", async () => {
    stubFetch(backend(WITH_PLUGIN, suite({ checks: [...suite().checks, stored(true)] })).route, asRole("editor"));
    renderApp(`/suites/${SUITE_ID}/edit`);
    const plugin = within(await screen.findByRole("group", { name: PLUGIN_CHECK.id }));
    expect((plugin.getByLabelText(`${PLUGIN_CHECK.id}: step`) as HTMLInputElement).value).toBe("5");
    expect(screen.queryByRole("status")).toBeNull();
  });
});

describe("suites.plugins (detail)", () => {
  it("marks a plugin check among the thresholds", async () => {
    stubFetch(backend(WITH_PLUGIN, suite({ checks: [...suite().checks, stored(true)] })).route, asRole("viewer"));
    renderApp(`/suites/${SUITE_ID}`);
    const table = await screen.findByRole("region", { name: `Thresholds of ${PLUGIN_CHECK.id}` });
    expect(within(table).getAllByRole("row")).toHaveLength(4);
    const heading = screen.getByRole("heading", { name: new RegExp(PLUGIN_CHECK.id.replaceAll(".", "\\.")) });
    expect(within(heading).getByText("plugin")).toBeTruthy();
    expect(screen.queryByText(/no longer installed/)).toBeNull();
    // Built-in checks carry no mark.
    expect(within(screen.getByRole("heading", { name: /spike/ })).queryByText("plugin")).toBeNull();
  });

  it("still shows a suite whose plugin check is no longer installed, and says so", async () => {
    stubFetch(backend(CATALOGUE, suite({ checks: [...suite().checks, stored(false)] })).route, asRole("viewer"));
    renderApp(`/suites/${SUITE_ID}`);
    expect(await screen.findByRole("heading", { name: "Feeders, hourly" })).toBeTruthy();
    expect(screen.getByText(/This plugin check is no longer installed on this server\. Runs skip it/)).toBeTruthy();
    const table = screen.getByRole("region", { name: `Thresholds of ${PLUGIN_CHECK.id}` });
    expect(within(table).getByText("step")).toBeTruthy();
    expect(within(table).getByText("override")).toBeTruthy();
    // The other checks are shown as before.
    expect(screen.getByRole("region", { name: "Thresholds of spike" })).toBeTruthy();
  });
});

describe("run report: skipped checks", () => {
  it("says why a plugin check did not run, once per check and reason", () => {
    expect(
      skippedLines([
        { check_id: "tby.latency", missing: "ingest_ts", series_id: "a" },
        { check: PLUGIN_CHECK.id, reason: "not installed", series_id: "a" },
        { check: PLUGIN_CHECK.id, reason: "not installed", series_id: "b" },
        { check: PLUGIN_CHECK.id, reason: "timed out after 30 s", series_id: "c" },
        { check_id: "tby.latency", missing: "ingest_ts", series_id: "b" },
      ]),
    ).toEqual([
      { check: "tby.latency", text: "needs ingest_ts", series: 2 },
      { check: PLUGIN_CHECK.id, text: "did not run: not installed", series: 2 },
      { check: PLUGIN_CHECK.id, text: "did not run: timed out after 30 s", series: 1 },
    ]);
    expect(skippedLines([])).toEqual([]);
  });
});
