import { screen, waitFor, within } from "@testing-library/react";
import { generateErrorText } from "../pages/reports/ReportDetail";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, detailText } from "../api";
import { featureNotLicensed, licenceRefusal, refusalOf, refusalText, type AdminLicence, type Licence } from "../licence";
import { actorText, describeDetails } from "../pages/admin/Audit";
import { packs, usedOf } from "../pages/admin/Licence";
import { skippedLines } from "../pages/RunReport";
import { adminRoute, adminState } from "./adminFake";
import { json, renderApp, stubFetch, type Route } from "./helpers";
import { asRole } from "./sourcesFake";
import { CATALOGUE, DATASETS, PLUGIN_CHECK, VEE_PRESETS } from "./suitesFake";

// The licence in the web app (spec 095): the banner, the admin tab, the panel of a feature
// that is not part of the licence, and the marks of a check the licence leaves out.

beforeEach(() => window.sessionStorage.clear());
afterEach(() => vi.restoreAllMocks());

const runs: Route = (url) => {
  if (url.startsWith("/api/runs")) return { items: [], next_cursor: null };
  throw new Error(`unexpected ${url}`);
};

const required = (feature: string) => json({ detail: { code: "licence_required", feature } }, 403);

function licence(state: Licence["state"], warning: string | null, more: Partial<Licence> = {}): Licence {
  return { state, expires_at: "2028-01-01T12:00:00Z", days_left: 12, warning, unlicensed_features: [], ...more };
}

const EXPIRING = licence("expiring", "The licence of this installation ends in 12 days, on 2028-01-01.");

describe("licence banner", () => {
  it("shows nothing with licensing off and with a valid licence", async () => {
    for (const quiet of [undefined, licence("valid", null, { days_left: 300 })]) {
      stubFetch(runs, quiet ? { licence: quiet } : {});
      const view = renderApp("/runs");
      await screen.findByRole("heading", { name: "Runs" });
      await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([url]) => url === "/api/licence")).toBe(true));
      expect(screen.queryByLabelText("Licence")).toBeNull();
      view.unmount();
    }
  });

  it("warns on every signed-in page while the licence is about to end, until it is dismissed for the session", async () => {
    stubFetch(runs, { licence: EXPIRING });
    const user = userEvent.setup();
    let view = renderApp("/runs");
    const banner = await screen.findByRole("status", { name: "Licence" });
    expect(banner.textContent).toContain("ends in 12 days, on 2028-01-01.");

    await user.click(within(banner).getByRole("button", { name: /Dismiss/ }));
    expect(screen.queryByLabelText("Licence")).toBeNull();
    view.unmount();

    // Another page of the same browser session: still dismissed.
    view = renderApp("/runs");
    await screen.findByRole("heading", { name: "Runs" });
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.filter(([url]) => url === "/api/licence").length).toBe(2));
    expect(screen.queryByLabelText("Licence")).toBeNull();
    view.unmount();

    // A new session is told again.
    window.sessionStorage.clear();
    renderApp("/runs");
    expect(await screen.findByRole("status", { name: "Licence" })).toBeTruthy();
  });

  it("shows a renewed licence that is about to end again, though the last one was dismissed", async () => {
    stubFetch(runs, { licence: EXPIRING });
    const user = userEvent.setup();
    const view = renderApp("/runs");
    await user.click(within(await screen.findByRole("status", { name: "Licence" })).getByRole("button", { name: /Dismiss/ }));
    view.unmount();
    stubFetch(runs, { licence: { ...EXPIRING, expires_at: "2029-01-01T12:00:00Z", warning: "The licence of this installation ends in 12 days, on 2029-01-01." } });
    renderApp("/runs");
    expect((await screen.findByRole("status", { name: "Licence" })).textContent).toContain("2029-01-01");
  });

  it.each([
    ["grace", "status", "The licence of this installation ended on 2028-01-01. What it allows stops on 2028-01-15 unless it is renewed."],
    ["expired", "alert", "The licence of this installation ended on 2028-01-01. Nothing can be added."],
    ["not_yet_valid", "alert", "The licence of this installation is not valid before 2028-02-01."],
    ["invalid", "alert", "The licence of this installation is not valid."],
    ["missing", "alert", "This installation has no licence."],
  ] as const)("shows the warning of the state %s and it cannot be dismissed", async (state, role, warning) => {
    stubFetch(runs, { licence: licence(state, warning, { days_left: state === "grace" ? -2 : null }) });
    renderApp("/runs");
    const banner = await screen.findByRole(role, { name: "Licence" });
    expect(banner.textContent).toBe(warning);
    expect(within(banner).queryByRole("button")).toBeNull();
    // It is there beside the page, not in its place.
    expect(await screen.findByRole("heading", { name: "Runs" })).toBeTruthy();
  });

  it("shows nothing when the state cannot be read, and the page works", async () => {
    stubFetch(runs, { licence: json({ detail: "boom" }, 500) });
    renderApp("/runs");
    expect(await screen.findByRole("heading", { name: "Runs" })).toBeTruthy();
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([url]) => url === "/api/licence")).toBe(true));
    expect(screen.queryByLabelText("Licence")).toBeNull();
  });

  it("tells an invited person that no seat is free", async () => {
    const refused = { code: "licence_limit", limit: "max_seats", allowed: 10, used: 10 };
    stubFetch(runs, { me: json({ detail: "no_access", email: "bo@example.org", licence: refused }, 403) });
    renderApp("/runs");
    expect(await screen.findByRole("heading", { name: "No access yet" })).toBeTruthy();
    expect(screen.getByRole("status").textContent).toContain("this installation's licence allows 10 seats, and 10 are in use");
    // Nobody signed in: the licence's state is not asked for.
    expect(vi.mocked(fetch).mock.calls.some(([url]) => url === "/api/licence")).toBe(false);
  });
});

const VALID: AdminLicence = {
  state: "valid",
  expires_at: "2028-01-01T12:00:00Z",
  days_left: 200,
  warning: null,
  unlicensed_features: [],
  id: "L-2027-0042",
  customer: "Example Plant GmbH",
  issued_at: "2027-01-01T12:00:00Z",
  not_before: null,
  key_id: "acme-2027",
  grace_days: 14,
  reason: null,
  entitlements: { max_series: 5000, max_seats: 10, check_packs: ["energy"], features: ["explorer", "reports"] },
  usage: { series: 1234, seats: 8, invited: 1 },
};

/** The admin area with `/api/admin/licence` answering `found`. */
function adminWith(found: AdminLicence | Response, options: Parameters<typeof stubFetch>[1] = {}) {
  const state = adminState();
  const admin = adminRoute(state);
  return stubFetch((url, init) => (url === "/api/admin/licence" ? (found instanceof Response ? found.clone() : found) : admin(url, init)), options);
}

describe("Admin: licence (spec 095)", () => {
  it("shows whom the licence is for, its period and state, what it names and the usage against it", async () => {
    adminWith(VALID);
    renderApp("/admin?tab=licence");
    const section = within(await screen.findByRole("region", { name: "Licence" }));
    expect(await section.findByText("Valid")).toBeTruthy();
    const text = (await screen.findByRole("region", { name: "Licence" })).textContent ?? "";
    expect(text).toContain("CustomerExample Plant GmbH");
    expect(text).toContain("Licence idL-2027-0042");
    expect(text).toContain("(200 days left)");
    expect(text).toContain("Grace period14 days after the end");
    expect(text).toContain("Signed with keyacme-2027");
    const names = within(screen.getByRole("region", { name: "What the licence names" })).getAllByRole("definition").map((d) => d.textContent);
    expect(names).toEqual(["5000", "10", "tby, energy", "the Explorer, quality reports"]);
    const usage = within(screen.getByRole("region", { name: "Usage" }));
    expect(usage.getAllByRole("definition").map((d) => d.textContent)).toEqual(["1234 of 5000", "8 of 10", "1 to people without a seat"]);
    expect(usage.queryByRole("status")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says when open invitations would pass the seat limit", async () => {
    adminWith({ ...VALID, usage: { series: 10, seats: 9, invited: 3 } });
    renderApp("/admin?tab=licence");
    const usage = within(await screen.findByRole("region", { name: "Usage" }));
    expect((await usage.findByRole("status")).textContent).toBe("Only 1 of them can be accepted: the others wait until a seat is free.");

    adminWith({ ...VALID, usage: { series: 10, seats: 10, invited: 2 } });
    const view = renderApp("/admin?tab=licence");
    await waitFor(() => expect(view.container.textContent).toContain("None of them can be accepted until a seat is free."));
  });

  it("says in one sentence that licensing is off", async () => {
    adminWith({ ...VALID, state: "off", expires_at: null, days_left: null, id: null, customer: null, issued_at: null, key_id: null, grace_days: null, entitlements: null, usage: null });
    renderApp("/admin?tab=licence");
    expect(await screen.findByText("Licensing is off on this installation: nothing is limited and no licence is needed.")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Usage" })).toBeNull();
    expect(screen.queryByText("Customer")).toBeNull();
  });

  it("shows the reason of a licence that is not valid, and the usage all the same", async () => {
    const warning = "The licence of this installation is not valid. Nothing can be added and the licensed features are off.";
    adminWith(
      { ...VALID, state: "invalid", warning, expires_at: null, days_left: null, id: null, customer: null, issued_at: null, key_id: null, entitlements: null, reason: "the signature does not match the key 'acme-2027'" },
      { licence: licence("invalid", warning, { expires_at: null, days_left: null }) },
    );
    renderApp("/admin?tab=licence");
    const section = await screen.findByRole("region", { name: "Licence" });
    expect(await within(section).findByText("Not valid")).toBeTruthy();
    expect(within(section).getByRole("alert").textContent).toBe("Why: the signature does not match the key 'acme-2027'.");
    expect(section.textContent).not.toContain("Customer");
    const usage = within(screen.getByRole("region", { name: "Usage" })).getAllByRole("definition").map((d) => d.textContent);
    expect(usage.slice(0, 2)).toEqual(["1234 (none can be added)", "8 (none can be added)"]);
  });

  it("keeps showing what an ended licence named, and says that none of it holds", async () => {
    adminWith({ ...VALID, state: "expired", days_left: -20, warning: "The licence of this installation ended on 2028-01-01." });
    renderApp("/admin?tab=licence");
    const section = await screen.findByRole("region", { name: "Licence" });
    expect(await within(section).findByText("Ended")).toBeTruthy();
    expect(section.textContent).toContain("Example Plant GmbH");
    expect(section.textContent).not.toContain("days left");
    expect(within(screen.getByRole("region", { name: "What the licence names" })).getByText(/None of this holds/)).toBeTruthy();
  });

  it("is a tab for org admins only", async () => {
    adminWith(VALID, asRole("admin"));
    renderApp("/admin?tab=licence");
    const nav = await screen.findByRole("navigation", { name: "Admin sections" });
    expect(within(nav).queryByRole("link", { name: "Licence" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Licence" })).toBeNull();
    expect(vi.mocked(fetch).mock.calls.some(([url]) => url === "/api/admin/licence")).toBe(false);
  });

  it("says so when the licence cannot be loaded", async () => {
    adminWith(json({ detail: "forbidden" }, 403));
    renderApp("/admin?tab=licence");
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load the licence");
  });
});

describe("a page whose feature is not part of the licence", () => {
  const panel = () => screen.findByRole("region", { name: "Not part of this licence" });

  it("reports: a panel instead of an error", async () => {
    stubFetch((url) => (url.startsWith("/api/reports") ? required("reports") : runs(url)), asRole("admin"));
    renderApp("/reports");
    expect((await panel()).textContent).toContain("This installation's licence does not include quality reports.");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("heading", { name: "Reports" })).toBeTruthy();
  });

  it("a report and an issue opened by their address: the same panel", async () => {
    stubFetch((url) => (url.startsWith("/api/reports") ? required("reports") : runs(url)), asRole("admin"));
    const view = renderApp("/reports/3f0e1d2c-0000-4000-8000-000000000001");
    expect(await panel()).toBeTruthy();
    view.unmount();
    renderApp("/reports/3f0e1d2c-0000-4000-8000-000000000001/issues/3f0e1d2c-0000-4000-8000-000000000002");
    expect(await panel()).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("embeds and API tokens: the panel, and what exists can still be revoked or deleted", async () => {
    // The api lists keys, accounts and tokens in every state; `/api/licence` names what is off.
    const admin = adminRoute(adminState());
    const key = { id: "k1", name: "operations portal", origins: ["https://portal.example.com"], created_at: "2026-12-01T00:00:00Z", last_used_at: null, revoked_at: null };
    const account = { id: "a1", name: "nightly export", role: "editor", disabled: false, created_at: "2026-12-01T00:00:00Z", tokens: 1 };
    const token = { id: "t1", name: "export job", role: "viewer", prefix: "ZmFrZS10", expires_at: "2027-03-01T00:00:00Z", created_at: "2026-12-01T00:00:00Z", last_used_at: null, revoked_at: null, state: "active" };
    const licence = { state: "valid" as const, expires_at: "2028-01-01T12:00:00Z", days_left: 200, warning: null, unlicensed_features: ["embeds", "api_tokens"] };
    const route = (url: string, init?: RequestInit) => {
      if (url === "/api/embed-keys") return { items: [key] };
      if (url === "/api/service-accounts") return { items: [account] };
      if (url === "/api/service-accounts/a1/tokens") return { items: [token] };
      return admin(url, init);
    };
    stubFetch(route, { licence });
    const view = renderApp("/admin?tab=embeds");
    expect((await panel()).textContent).toContain("does not include embedded charts");
    const keys = await screen.findByRole("list", { name: "Embed keys" });
    expect(within(keys).getByRole("button", { name: "Revoke" })).toBeTruthy();
    expect(within(keys).queryByRole("button", { name: "Edit origins" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Add/ })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    view.unmount();

    stubFetch(route, { licence });
    renderApp("/admin?tab=tokens");
    expect((await panel()).textContent).toContain("does not include API tokens and service accounts");
    const accounts = await screen.findByRole("list", { name: "Service accounts" });
    expect(within(accounts).getByRole("button", { name: "Delete" })).toBeTruthy();
    expect(await within(accounts).findByRole("button", { name: "Revoke" })).toBeTruthy();
    expect(within(accounts).queryByRole("button", { name: /Enable|Disable/ })).toBeNull();
    expect(within(accounts).queryByRole("combobox")).toBeNull();
    expect(within(accounts).queryByRole("button", { name: /Issue|Add/ })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("embeds: a list the licence refuses (an older api) shows the panel and no error", async () => {
    const admin = adminRoute(adminState());
    stubFetch((url, init) => (url.startsWith("/api/embed-keys") ? required("embeds") : admin(url, init)));
    renderApp("/admin?tab=embeds");
    expect((await panel()).textContent).toContain("does not include embedded charts");
    expect(screen.queryByRole("button", { name: /Add/ })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a report's Generate refused by the licence says so, not that admins are needed", () => {
    const refused = new ApiError(403, "x", { detail: { code: "licence_required", feature: "reports" } });
    expect(generateErrorText(refused)).toBe("This installation's licence does not include quality reports.");
    expect(generateErrorText(new ApiError(403, "forbidden", { detail: "forbidden" }))).toBe("Only workspace admins change reports.");
  });

  it("the Explorer: the panel when a query is refused", async () => {
    const id = "3f0e1d2c-0000-4000-8000-000000000001";
    stubFetch((url, init) => {
      const path = url.split("?")[0]!;
      if (path === "/api/explorer/query" && init?.method === "POST") return required("explorer");
      if (path === "/api/series") {
        return {
          items: [{ id, source_id: "s", external_id: "e", name: "Feeder", unit: "kW", kind: "measurement", latest_score: null, corrected_score: null, open_findings: 0, last_run_at: null }],
          next_cursor: null,
        };
      }
      if (path.startsWith("/api/series/")) return { id, name: "Feeder", unit: "kW" };
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    renderApp("/explorer");
    const catalogue = await screen.findByRole("list", { name: "Catalogue" });
    await user.click(within(catalogue).getByRole("checkbox", { name: /Feeder/ }));
    await user.click(screen.getByRole("button", { name: "Use these series" }));
    await screen.findByRole("list", { name: "Tables" });
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect((await panel()).textContent).toContain("does not include the Explorer");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("another refusal stays an error", async () => {
    stubFetch((url) => (url.startsWith("/api/reports") ? json({ detail: "forbidden" }, 403) : runs(url)), asRole("admin"));
    renderApp("/reports");
    expect((await screen.findByRole("alert")).textContent).toContain("Could not load reports");
    expect(screen.queryByRole("region", { name: "Not part of this licence" })).toBeNull();
  });
});

describe("checks the licence leaves out", () => {
  it("are marked in the suite editor, and say what a run does with them once switched on", async () => {
    const catalogue = [CATALOGUE[0]!, { ...CATALOGUE[1]!, licensed: false }, CATALOGUE[2]!, { ...PLUGIN_CHECK, licensed: false }];
    stubFetch((url) => {
      if (url === "/api/checks/catalogue") return catalogue;
      if (url === "/api/datasets?limit=100") return DATASETS;
      if (url === "/api/suites/presets") return VEE_PRESETS;
      throw new Error(`unexpected ${url}`);
    }, asRole("editor"));
    const user = userEvent.setup();
    renderApp("/suites/new");
    await screen.findByLabelText("Name");
    const group = (id: string) => within(screen.getByRole("group", { name: id }));
    expect(group("range").getByText("not in this licence")).toBeTruthy();
    expect(group(PLUGIN_CHECK.id).getByText("not in this licence")).toBeTruthy();
    expect(group("spike").queryByText("not in this licence")).toBeNull();
    expect(group("drift").queryByText("not in this licence")).toBeNull();

    // The plugin check is off in a new suite: the sentence comes with switching it on.
    expect(group(PLUGIN_CHECK.id).queryByText(/Runs skip it/)).toBeNull();
    await user.click(screen.getByRole("switch", { name: `Run ${PLUGIN_CHECK.id}` }));
    expect(group(PLUGIN_CHECK.id).getByText(/does not allow this check\. Runs skip it/)).toBeTruthy();
  });

  it("are listed in a run's skipped checks in words", () => {
    const lines = skippedLines([
      { check: "energy.pv.clipping", reason: "licence" },
      { check: "energy.pv.clipping", reason: "licence" },
      { check: "plugin.example.round_numbers", reason: "not installed" },
      { check_id: "tby.physical_range", missing: "physical_min/physical_max (or unit)" },
    ]);
    expect(lines).toEqual([
      { check: "energy.pv.clipping", text: "did not run: not allowed by this installation's licence", series: 2 },
      { check: "plugin.example.round_numbers", text: "did not run: not installed", series: 1 },
      { check: "tby.physical_range", text: "needs physical_min/physical_max (or unit)", series: 1 },
    ]);
  });
});

describe("licence helpers", () => {
  it("read a refusal from an answer and say it in words", () => {
    const limit = { code: "licence_limit", limit: "max_series", allowed: 100, used: 100 };
    expect(refusalOf(limit)).toEqual(limit);
    expect(refusalOf({ code: "licence_limit", limit: "max_widgets", allowed: 1, used: 1 })).toBeNull();
    expect(refusalOf({ code: "licence_required" })).toBeNull();
    expect(refusalOf("licence_required")).toBeNull();
    const error = new ApiError(403, "x", { detail: { code: "licence_required", feature: "reports" } });
    expect(licenceRefusal(error)).toEqual({ code: "licence_required", feature: "reports" });
    expect(featureNotLicensed(error)).toBe("reports");
    expect(featureNotLicensed(new ApiError(403, "x", { detail: limit }))).toBeNull();
    expect(featureNotLicensed(new ApiError(404, "x", { detail: { code: "licence_required", feature: "reports" } }))).toBeNull();
    expect(featureNotLicensed(new ApiError(403, "forbidden", { detail: "forbidden" }))).toBeNull();
    expect(featureNotLicensed(new Error("offline"))).toBeNull();

    expect(refusalText({ code: "licence_required", feature: "flight" })).toBe("This installation's licence does not include the Arrow Flight service");
    expect(refusalText({ code: "licence_required", feature: "teleport" })).toBe("This installation's licence does not include teleport");
    expect(refusalText({ code: "licence_limit", limit: "max_series", allowed: 100, used: 100 })).toBe(
      "This installation's licence allows 100 series, and 100 are in use",
    );
    expect(refusalText({ code: "licence_limit", limit: "max_seats", allowed: 1, used: 1 })).toBe("This installation's licence allows 1 seat, and 1 are in use");
    expect(refusalText({ code: "licence_limit", limit: "max_seats", allowed: 0, used: 4 })).toBe("This installation's licence allows no new seats at the moment");
  });

  it("an error line of the api client says a refusal in words instead of the status", () => {
    expect(detailText({ code: "licence_limit", limit: "max_series", allowed: 100, used: 100 })).toBe(
      "this installation's licence allows 100 series, and 100 are in use",
    );
    expect(detailText({ code: "licence_limit", limit: "max_series", allowed: 0, used: 7 })).toBe("this installation's licence allows no new series at the moment");
    expect(detailText({ code: "licence_required", feature: "api_tokens" })).toBe("api tokens: not part of this installation's licence");
    expect(detailText({ code: "something_else" })).toBeNull();
  });

  it("a change of the licence reads as the system's in the audit log", () => {
    const details = { state: "expiring", licence_id: "L-1", key_id: "acme-2027", expires_at: "2028-01-01T12:00:00Z", previous_state: "valid", previous_licence_id: "L-1" };
    expect(describeDetails(details)).toBe(
      "state: expiring · licence_id: L-1 · key_id: acme-2027 · expires_at: 2028-01-01T12:00:00Z · previous_state: valid · previous_licence_id: L-1",
    );
    // The first record has nothing before it.
    expect(describeDetails({ state: "missing", licence_id: null, key_id: null, expires_at: null, previous_state: null, previous_licence_id: null })).toBe("state: missing");
    expect(actorText({ actor: null, action: "licence.changed", details })).toBe("system");
  });

  it("counts against a limit and names the packs", () => {
    expect(usedOf(12, 100)).toBe("12 of 100");
    expect(usedOf(12, null)).toBe("12 (no limit)");
    expect(packs([])).toBe("The generic checks (tby) only");
    expect(packs(["energy", "water"])).toBe("tby, energy, water");
    expect(packs(["tby"])).toBe("The generic checks (tby) only");
    expect(packs(["energy", "*"])).toBe("Every pack");
  });
});
