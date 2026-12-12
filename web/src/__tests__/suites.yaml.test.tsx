// Rules per series and the suite's YAML form on the suites pages and the run report (spec 047).
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ruleLines } from "../pages/RunReport";
import { checksOf, draftOf, ruleText, whereText } from "../suiteParams";
import { suitePatch, yamlErrorText, type Suite, type SuiteRule } from "../suites";
import { ApiError } from "../api";
import { json, makeRun, renderApp, stubFetch } from "./helpers";
import { asRole } from "./sourcesFake";
import { CATALOGUE, DATASETS, SUITE_ID, bodyOf, suite } from "./suitesFake";

afterEach(() => vi.restoreAllMocks());

const FEEDERS: SuiteRule = { where: { name: "feeder-*", unit: ["kW", "MW"] }, params: { threshold: 8 } };
const STATUS: SuiteRule = { where: { kind: ["status"] }, skip: true };
const YAML = `suite: Feeders, hourly
dataset: Feeders
schedule: 5 * * * *
checks:
- check: spike
  params:
    threshold: 6
  for_each:
  - where:
      name: feeder-*
      unit:
      - kW
      - MW
    params:
      threshold: 8
  - where:
      kind: status
    skip: true
- check: range
`;

/** The fixture suite with the two rules of the spec's example on its spike check, and one
 * rule on the check that is off. */
function ruled(): Suite {
  const base = suite();
  const [spike, range, drift] = base.checks;
  return {
    ...base,
    checks: [
      { ...spike!, rules: [FEEDERS, STATUS] },
      { ...range!, rules: [] },
      { ...drift!, rules: [{ where: { metadata: { site: "north", line: 3 } }, skip: true }] },
    ],
  };
}

type Sent = { method: string; url: string; body: unknown };

/** A fake backend of one suite's page and forms; `put` answers a YAML save. */
function backend(put: (text: string) => unknown = () => ruled(), stored = ruled()) {
  const sent: Sent[] = [];
  const state = { yaml: YAML, suite: stored };
  const base = `/api/suites/${stored.id}`;
  const route = (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (method !== "GET") sent.push({ method, url, body: bodyOf(init) });
    if (url === base && method === "GET") return state.suite;
    if (url === base && method === "PATCH") return state.suite;
    if (url === `${base}/yaml` && method === "GET") return { yaml: state.yaml };
    if (url === `${base}/yaml` && method === "PUT") {
      const text = (bodyOf(init) as { yaml: string }).yaml;
      const answer = put(text);
      if (!(answer instanceof Response)) {
        state.yaml = text;
        state.suite = answer as Suite;
      }
      return answer;
    }
    if (url === "/api/checks/catalogue") return CATALOGUE;
    if (url === "/api/datasets?limit=100") return DATASETS;
    if (url.startsWith("/api/runs?")) return { items: [], next_cursor: null };
    if (url === "/api/suites?limit=100") return { items: [], next_cursor: null };
    throw new Error(`unexpected ${method} ${url}`);
  };
  return { route, sent, state };
}

const refused = (msg: string) => json({ detail: [{ loc: ["body", "yaml"], msg, type: "value_error" }] }, 422);

describe("suites.yaml (suite page)", () => {
  it("lists each check's rules under it", async () => {
    stubFetch(backend().route, asRole("viewer"));
    renderApp(`/suites/${SUITE_ID}`);
    const rules = within(await screen.findByRole("list", { name: /Rules per series of spike/ }));
    expect(rules.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "where name is feeder-*, unit is kW or MW: threshold 8",
      "where kind is status: not run",
    ]);
    // A check without rules has no list; one that is off says its rules are kept.
    expect(screen.queryByRole("list", { name: /Rules per series of range/ })).toBeNull();
    expect(screen.getByText("drift (1 rule kept)")).toBeTruthy();
  });

  it("shows the YAML with Copy; a viewer gets no Edit", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    stubFetch(backend().route, asRole("viewer"));
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockImplementation(writeText);
    renderApp(`/suites/${SUITE_ID}`);
    const section = within(await screen.findByRole("region", { name: "YAML" }));
    await waitFor(() => expect(section.getByLabelText("The suite as YAML").textContent).toBe(YAML));
    await user.click(section.getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith(YAML);
    expect(await section.findByText("Copied.")).toBeTruthy();
    expect(section.queryByRole("button", { name: "Edit YAML" })).toBeNull();
    expect(section.queryByLabelText("Suite as YAML")).toBeNull();
  });

  it("says when the text could not be copied", async () => {
    stubFetch(backend().route, asRole("viewer"));
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new Error("denied"));
    renderApp(`/suites/${SUITE_ID}`);
    const section = within(await screen.findByRole("region", { name: "YAML" }));
    await user.click(await section.findByRole("button", { name: "Copy" }));
    expect(await section.findByText("Could not copy; select the text instead.")).toBeTruthy();
  });

  it("lets an editor edit and save the YAML, and shows the saved suite", async () => {
    const saved: Suite = { ...ruled(), name: "Feeders, daily", checks: [{ ...ruled().checks[0]!, rules: [STATUS] }] };
    const { route, sent } = backend(() => saved);
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp(`/suites/${SUITE_ID}`);
    const section = within(await screen.findByRole("region", { name: "YAML" }));
    await user.click(await section.findByRole("button", { name: "Edit YAML" }));
    const area = section.getByLabelText("Suite as YAML") as HTMLTextAreaElement;
    expect(area.value).toBe(YAML);
    const edited = YAML.replace("Feeders, hourly", "Feeders, daily");
    await user.clear(area);
    await user.click(area);
    await user.paste(edited);
    await user.click(section.getByRole("button", { name: "Save YAML" }));

    expect(await screen.findByRole("heading", { name: "Feeders, daily" })).toBeTruthy();
    expect(sent).toEqual([{ method: "PUT", url: `/api/suites/${SUITE_ID}/yaml`, body: { yaml: edited } }]);
    // The section shows the YAML again, as the server now has it, and the page the new rules.
    await waitFor(() => expect(section.getByLabelText("The suite as YAML").textContent).toBe(edited));
    expect(section.queryByLabelText("Suite as YAML")).toBeNull();
    const rules = within(screen.getByRole("list", { name: /Rules per series of spike/ }));
    expect(rules.getAllByRole("listitem").map((li) => li.textContent)).toEqual(["where kind is status: not run"]);
  });

  it("does not take changes while the save is under way", async () => {
    const { route } = backend();
    let finish: (suite: Suite) => void = () => {};
    const held = new Promise<Suite>((resolve) => (finish = resolve));
    const isPut = (url: string, init?: RequestInit) => url.endsWith("/yaml") && init?.method === "PUT";
    stubFetch((url, init) => (isPut(url, init) ? held : route(url, init)), asRole("editor"));
    const user = userEvent.setup();
    renderApp(`/suites/${SUITE_ID}`);
    const section = within(await screen.findByRole("region", { name: "YAML" }));
    await user.click(await section.findByRole("button", { name: "Edit YAML" }));
    const area = section.getByLabelText("Suite as YAML") as HTMLTextAreaElement;
    await user.click(section.getByRole("button", { name: "Save YAML" }));

    await waitFor(() => expect(area.readOnly).toBe(true));
    await user.type(area, "# typed too late");
    expect(area.value).toBe(YAML);
    finish(ruled());
    await waitFor(() => expect(section.queryByLabelText("Suite as YAML")).toBeNull());
  });

  it("keeps the text and shows the place when the API refuses it, then saves the correction", async () => {
    const place = "checks[0].for_each[0].params.treshold: `spike` has no parameter `treshold`";
    const { route, sent } = backend((text) => (text.includes("treshold") ? refused(place) : ruled()));
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp(`/suites/${SUITE_ID}`);
    const section = within(await screen.findByRole("region", { name: "YAML" }));
    await user.click(await section.findByRole("button", { name: "Edit YAML" }));
    const area = section.getByLabelText("Suite as YAML") as HTMLTextAreaElement;
    const wrong = YAML.replace("threshold: 8", "treshold: 8");
    await user.clear(area);
    await user.click(area);
    await user.paste(wrong);
    await user.click(section.getByRole("button", { name: "Save YAML" }));

    const alert = await section.findByRole("alert");
    expect(alert.textContent).toBe(`Not saved: ${place}`);
    // The text area keeps what was typed and points at the error.
    expect(area.value).toBe(wrong);
    expect(area.getAttribute("aria-invalid")).toBe("true");
    expect(area.getAttribute("aria-describedby")).toBe(alert.id);

    await user.clear(area);
    await user.click(area);
    await user.paste(YAML);
    await user.click(section.getByRole("button", { name: "Save YAML" }));
    await waitFor(() => expect(section.queryByLabelText("Suite as YAML")).toBeNull());
    expect(section.queryByRole("alert")).toBeNull();
    expect(sent.map((s) => (s.body as { yaml: string }).yaml)).toEqual([wrong, YAML]);
  });

  it("drops the edit and its error on Cancel", async () => {
    const { route, sent } = backend(() => refused("suite: must be text (quote it if YAML reads it as a number)"));
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    renderApp(`/suites/${SUITE_ID}`);
    const section = within(await screen.findByRole("region", { name: "YAML" }));
    await user.click(await section.findByRole("button", { name: "Edit YAML" }));
    await user.type(section.getByLabelText("Suite as YAML"), "x");
    await user.click(section.getByRole("button", { name: "Save YAML" }));
    expect((await section.findByRole("alert")).textContent).toContain("suite: must be text");
    await user.click(section.getByRole("button", { name: "Cancel" }));
    expect(section.queryByRole("alert")).toBeNull();
    expect(section.getByLabelText("The suite as YAML").textContent).toBe(YAML);
    // Editing again starts from the stored text, without the old error.
    await user.click(section.getByRole("button", { name: "Edit YAML" }));
    expect((section.getByLabelText("Suite as YAML") as HTMLTextAreaElement).value).toBe(YAML);
    expect(section.queryByRole("alert")).toBeNull();
    expect(sent).toHaveLength(1);
  });

  it("puts a refusal into words", () => {
    const api = (status: number, body: unknown) => new ApiError(status, "fallback", body);
    expect(yamlErrorText(null)).toBeNull();
    expect(yamlErrorText(api(422, { detail: [{ loc: ["body", "yaml"], msg: "line 3: tags are not allowed" }] }))).toBe(
      "line 3: tags are not allowed",
    );
    expect(yamlErrorText(api(409, { detail: "a suite with this name already exists" }))).toMatch(/^suite: a suite with this name/);
    expect(yamlErrorText(api(403, null))).toBe("You need the editor role to change suites.");
    expect(yamlErrorText(api(500, null))).toBe("fallback");
    expect(yamlErrorText(new Error("offline"))).toBe("offline");
  });
});

describe("suites.yaml (form)", () => {
  it("says how many rules a check has and keeps them when the suite is saved", async () => {
    const { route, sent } = backend();
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    const { router } = renderApp(`/suites/${SUITE_ID}/edit`);
    const spike = within(await screen.findByRole("group", { name: "spike" }));
    expect(spike.getByText(/^2 rules per series\. Saving this form keeps them/)).toBeTruthy();
    expect(within(screen.getByRole("group", { name: "drift" })).getByText(/^1 rule per series\. Saving this form keeps it/)).toBeTruthy();
    expect(within(screen.getByRole("group", { name: "range" })).queryByText(/per series\./)).toBeNull();

    await user.clear(screen.getByLabelText("spike: threshold"));
    await user.type(screen.getByLabelText("spike: threshold"), "5");
    await user.click(screen.getByRole("button", { name: "Save suite" }));
    await waitFor(() => expect(router.state.location.pathname).toBe(`/suites/${SUITE_ID}`));
    expect(sent).toEqual([
      {
        method: "PATCH",
        url: `/api/suites/${SUITE_ID}`,
        body: {
          checks: [
            { id: "spike", enabled: true, params: { threshold: 5 }, rules: [FEEDERS, STATUS] },
            { id: "range", enabled: true, params: {} },
            { id: "drift", enabled: false, params: {}, rules: [{ where: { metadata: { site: "north", line: 3 } }, skip: true }] },
          ],
        },
      },
    ]);
  });

  it("sends nothing when only rules are there and nothing changed", async () => {
    const { route, sent } = backend();
    stubFetch(route, asRole("editor"));
    const user = userEvent.setup();
    const { router } = renderApp(`/suites/${SUITE_ID}/edit`);
    await user.click(await screen.findByRole("button", { name: "Save suite" }));
    await waitFor(() => expect(router.state.location.pathname).toBe(`/suites/${SUITE_ID}`));
    expect(sent).toEqual([]);
  });

  it("carries rules through the draft, also of a check that is switched off", () => {
    const stored = ruled().checks;
    const draft = draftOf(CATALOGUE, stored);
    expect(draft.spike?.rules).toEqual([FEEDERS, STATUS]);
    expect(draft.range?.rules).toBeUndefined();
    const off = { ...draft, spike: { ...draft.spike!, enabled: false } };
    const { checks } = checksOf(CATALOGUE, off);
    expect(checks[0]).toEqual({ id: "spike", enabled: false, params: { threshold: 6 }, rules: [FEEDERS, STATUS] });
    expect(checks[1]).toEqual({ id: "range", enabled: true, params: {} });
    // The patch sees rules: an input without them is a change of the checks.
    const input = { name: "Feeders, hourly", dataset_id: ruled().dataset_id!, schedule: "5 * * * *", enabled: true };
    const same = checksOf(CATALOGUE, draft).checks;
    expect(suitePatch(ruled(), { ...input, checks: same })).toEqual({});
    const without = same.map(({ id, enabled, params }) => ({ id, enabled, params }));
    expect(suitePatch(ruled(), { ...input, checks: without })).toEqual({ checks: without });
  });

  it("puts rules into words", () => {
    expect(ruleText(FEEDERS)).toBe("where name is feeder-*, unit is kW or MW: threshold 8");
    expect(ruleText(STATUS)).toBe("where kind is status: not run");
    expect(whereText({ unit: ["kW", "MW", "GW"], kind: ["counter", "status"] })).toBe("unit is kW, MW or GW, kind is counter or status");
    expect(ruleText({ where: { metadata: { site: "north", line: 3, spare: false } }, params: { t: 8, cluster_gap: "2h", ignore: [1, 2] } })).toBe(
      "where site is north, line is 3, spare is false: t 8, cluster_gap 2h, ignore [1,2]",
    );
  });
});

describe("suites.yaml (run report)", () => {
  it("names the rules that decided", async () => {
    const run = makeRun({
      trigger: "suite",
      stats: {
        n_samples: 72,
        n_findings: 0,
        skipped_checks: [],
        rules: [
          { check: "tby.spikes", rule: 0, series: 12, skip: false },
          { check: "tby.spikes", rule: 1, series: 1, skip: true },
          { check: "tby.flatline", rule: 0, series: 0, skip: true },
        ],
      },
    });
    stubFetch((url) => {
      if (url === `/api/runs/${run.id}`) return run;
      if (url.startsWith("/api/findings?run_id=")) return { items: [], next_cursor: null };
      if (url.startsWith(`/api/series/${run.series[0]!.id}/scores`)) return { items: [], next_cursor: null };
      if (url === `/api/series/${run.series[0]!.id}`) return { id: "s", source_id: "u", external_id: "pump-1", name: "Pump 1", unit: "bar", kind: "measurement", physical_min: 0, physical_max: 16, operational_min: null, operational_max: null, latest_score: null, open_findings: 0, n_runs: 1, last_run_at: null };
      throw new Error(`unexpected ${url}`);
    });
    renderApp(`/runs/${run.id}`);
    const section = within(await screen.findByRole("region", { name: "Rules per series" }));
    expect(section.getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "tby.spikes: rule 1 on 12 series",
      "tby.spikes: rule 2 on 1 series (not run there)",
      "tby.flatline: rule 1 matched no series",
    ]);
  });

  it("has no rules section for a run without rules", async () => {
    const run = makeRun();
    stubFetch((url) => {
      if (url === `/api/runs/${run.id}`) return run;
      if (url.startsWith("/api/findings?run_id=")) return { items: [], next_cursor: null };
      if (url.startsWith(`/api/series/${run.series[0]!.id}/scores`)) return { items: [], next_cursor: null };
      if (url === `/api/series/${run.series[0]!.id}`) return { id: "s", source_id: "u", external_id: "pump-1", name: "Pump 1", unit: "bar", kind: "measurement", physical_min: 0, physical_max: 16, operational_min: null, operational_max: null, latest_score: null, open_findings: 0, n_runs: 1, last_run_at: null };
      throw new Error(`unexpected ${url}`);
    });
    renderApp(`/runs/${run.id}`);
    expect(await screen.findByRole("region", { name: "Scores" })).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Rules per series" })).toBeNull();
    expect(ruleLines([])).toEqual([]);
  });
});
