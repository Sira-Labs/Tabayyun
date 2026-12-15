import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { dialogs } from "../pages/admin/ui";
import { PASSWORD_HEADER } from "../shares";
import { WORKSPACE_HEADER, setWorkspaceId } from "../workspace";
import { adminRoute, adminState } from "./adminFake";
import { json, renderApp, stubFetch } from "./helpers";
import { REPORT_ID, report } from "./reportsFake";
import { asRole } from "./sourcesFake";
import {
  NED,
  NEW_ISSUE,
  OLD_ISSUE,
  REPORT_NAME,
  SHARED_ISSUES,
  TOKEN,
  door,
  grant,
  refusal,
  share,
  summary,
  withShares,
  type DoorFake,
} from "./sharesFake";

afterEach(() => vi.restoreAllMocks());

const SENTENCE = "The report with its issues, each as PDF and CSV.";
const REPORT_SUMMARY = summary({ resource_type: "report", resource_name: REPORT_NAME, scope: {}, window: null });
const LINK = `/api/share/${TOKEN}`;
const PAGE = `/share/${TOKEN}`;

/** The report's page over a fake backend of one report without issues. */
function reportPage(role: "viewer" | "editor" | "admin") {
  const base = `/api/reports/${REPORT_ID}`;
  stubFetch((url, init) => {
    const method = init?.method ?? "GET";
    if (url === base && method === "GET") return report({ last_issue: null });
    if (url === `${base}/issues` && method === "GET") return { items: [], next_cursor: null };
    throw new Error(`unexpected ${method} ${url}`);
  });
  return withShares({ as: asRole(role) });
}

/** A reader page on a door with a report behind it; a request that is not the door's is a stranger. */
function open(path: string, base: string, overrides: Partial<DoorFake> = {}) {
  const { fake, route } = door(base, { summary: REPORT_SUMMARY, issues: SHARED_ISSUES, ...overrides });
  const strangers: string[] = [];
  stubFetch((url, init) => {
    const out = route(url, init);
    if (out !== undefined) return out;
    if (url === "/api/shared-with-me") return { items: [] };
    strangers.push(url);
    return json({ detail: "not found" }, 404);
  });
  // A signed-in visitor of this browser has a workspace chosen.
  setWorkspaceId("w1");
  const user = userEvent.setup();
  const app = renderApp(path);
  const asked = () => fake.sent.map((r) => r.url);
  return { fake, user, app, asked, strangers };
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

const issueButtons = async () => within(await screen.findByRole("list", { name: "Issues, newest first" })).getAllByRole("button");

describe("shares.report: the report page", () => {
  it("shows Share to admins of the workspace only", async () => {
    for (const role of ["viewer", "editor"] as const) {
      const fake = reportPage(role);
      const { unmount } = renderApp(`/reports/${REPORT_ID}`);
      await screen.findByRole("heading", { level: 1, name: REPORT_NAME });
      await screen.findByText(/No issue yet/);
      expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
      expect(fake.lists).toHaveLength(0);
      unmount();
    }
    const fake = reportPage("admin");
    renderApp(`/reports/${REPORT_ID}`);
    expect(await screen.findByRole("button", { name: "Share" })).toBeTruthy();
    // The dialog reads nothing before it is opened.
    expect(fake.lists).toHaveLength(0);
  });

  it("shares the report by link, without scope fields, and says what the reader will see", async () => {
    const fake = reportPage("admin");
    const user = userEvent.setup();
    renderApp(`/reports/${REPORT_ID}`);
    await user.click(await screen.findByRole("button", { name: "Share" }));
    const dialog = screen.getByRole("dialog", { name: `Share ${REPORT_NAME}` });
    expect(screen.getByTestId("share-sentence").textContent).toBe(SENTENCE);
    expect(screen.getByTestId("share-report-note").textContent).toBe(
      "The reader sees the report's name and window and every issue it keeps, also those made later. Not part of the share: the recipients, the schedule and what became of the emails.",
    );
    // No choice of time, of days or of a layer: a report is shared whole.
    expect(within(dialog).queryByRole("group", { name: "Time" })).toBeNull();
    expect(within(dialog).queryByLabelText("Number of days")).toBeNull();
    expect(within(dialog).queryAllByRole("radio")).toEqual([]);
    // The report's live shares, and no other resource's.
    await waitFor(() => expect(Object.fromEntries(fake.lists[0]!)).toEqual({ resource_type: "report", resource_id: REPORT_ID, state: "active" }));
    expect(await within(dialog).findByText("Not shared with anybody yet.")).toBeTruthy();

    await user.click(within(dialog).getByRole("tab", { name: "Link" }));
    const form = within(within(dialog).getByRole("form", { name: "Share by link" }));
    await user.type(form.getByLabelText("Password (optional)"), "correct horse");
    await user.type(form.getByLabelText("Note (optional)"), "for the asset owner");
    await user.click(form.getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    const { expires_at: expiresAt, ...sent } = fake.created[0]!;
    expect(sent).toEqual({
      resource_type: "report",
      resource_id: REPORT_ID,
      scope: {},
      subject: { type: "link" },
      label: "for the asset owner",
      password: "correct horse",
    });
    expect(typeof expiresAt).toBe("string");
    // The link is shown once, with what it shows.
    expect(((await within(dialog).findByRole("textbox", { name: "Link" })) as HTMLInputElement).value).toBe(`${window.location.origin}/share/${TOKEN}`);
    expect(screen.getByTestId("share-made").textContent).toBe(`This link shows: ${SENTENCE}`);
    const live = await within(dialog).findByRole("list", { name: "Shared now" });
    expect(within(live).getAllByRole("listitem")).toHaveLength(1);
    expect(live.textContent).toContain("Link with a password");
    expect(live.textContent).toContain(SENTENCE);

    // Revoking it from the same dialog.
    vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    await user.click(within(live).getByRole("button", { name: "Revoke the link for the asset owner" }));
    await waitFor(() => expect(fake.revoked).toHaveLength(1));
    expect(await within(dialog).findByText("The link was revoked.")).toBeTruthy();
  });

  it("shares the report with a person, and a refusal does not outlive the next attempt", async () => {
    const fake = reportPage("admin");
    const user = userEvent.setup();
    renderApp(`/reports/${REPORT_ID}`);
    await user.click(await screen.findByRole("button", { name: "Share" }));
    const dialog = screen.getByRole("dialog");
    await user.type(within(dialog).getByRole("searchbox"), "ned");
    await user.click(await within(dialog).findByRole("radio", { name: /Ned/ }));

    // The server refuses once (the report was deleted meanwhile, an expiry it does not take).
    fake.onCreate = () => refusal(422, "invalid_expiry", "expires_at", "must be in the future");
    await user.click(within(dialog).getByRole("button", { name: "Share with Ned" }));
    expect((await within(dialog).findByRole("alert")).textContent).toBe("must be in the future");
    // Changing the field takes the message away, before anything is sent again.
    await user.selectOptions(within(dialog).getAllByLabelText("Expires")[0]!, "30");
    expect(within(dialog).queryByRole("alert")).toBeNull();
    fake.onCreate = () => refusal(404, "not found");
    await user.click(within(dialog).getByRole("button", { name: "Share with Ned" }));
    expect((await within(dialog).findByRole("alert")).textContent).toBe("not found");

    fake.onCreate = undefined;
    await user.click(within(dialog).getByRole("button", { name: "Share with Ned" }));
    expect(await within(dialog).findByText("Shared with Ned.")).toBeTruthy();
    expect(within(dialog).queryByRole("alert")).toBeNull();
    const { expires_at: expiresAt, ...sent } = fake.created.at(-1)!;
    expect(sent).toEqual({ resource_type: "report", resource_id: REPORT_ID, scope: {}, subject: { type: "user", id: NED.id } });
    expect(typeof expiresAt).toBe("string");
  });
});

describe("shares.report: the link page", () => {
  it("shows the report with its issues and the newest one, without a session", async () => {
    const { fake, asked, strangers, app } = open(PAGE, LINK);
    const banner = await screen.findByTestId("share-banner");
    expect(within(banner).getByRole("heading", { level: 1 }).textContent).toBe(REPORT_NAME);
    expect(screen.getByTestId("share-scope").textContent).toBe(SENTENCE);
    const body = await screen.findByRole("region", { name: "Shared report" });
    expect(body.textContent).toContain("Last 7 full days (UTC) · covers: asset path starts with plant/a");

    const buttons = await issueButtons();
    expect(buttons.map((b) => b.textContent)).toEqual([
      "2026-12-07 to 2026-12-13made 2026-12-14 09:00:03 UTC+03:00",
      "2026-11-30 to 2026-12-06made 2026-12-07 09:00:02 UTC+03:00",
    ]);
    // No issue is named in the URL: the newest is the chosen one.
    expect(buttons.map((b) => b.getAttribute("aria-current"))).toEqual(["true", null]);
    expect(await within(body).findByRole("heading", { level: 2, name: "2026-12-07 to 2026-12-13" })).toBeTruthy();
    // Drawn as the reports page draws an issue, in its plain mode.
    const facts = within(within(body).getByRole("region", { name: "About this issue" }));
    expect(facts.getByText("Plant A")).toBeTruthy();
    expect(facts.getByText("2026-12-07 to 2026-12-13 (7 full days, UTC)")).toBeTruthy();
    expect(facts.getByText("asset path starts with plant/a")).toBeTruthy();
    expect(facts.getByText("2026-12-14 09:00:03 UTC+03:00")).toBeTruthy();
    expect(within(body).getByText("9,950 of 10,000 series scored; the CSV lists the 5,000 with the lowest overall score")).toBeTruthy();
    const worst = within(body).getByRole("table", { name: "Worst series, lowest value first" });
    expect(within(worst).getByText("Feeder 5 flow")).toBeTruthy();
    expect(within(body).getByRole("list", { name: "Sources and their health" }).textContent).toContain("Historian");
    const group = within(body).getByRole("group", { name: "Downloads" });
    expect(within(group).getAllByRole("button").map((b) => b.textContent)).toEqual(["Download PDF (the summary)", "Download CSV (one row per series)"]);
    // Nothing of the workspace's own business, and no way into it.
    expect(body.textContent).not.toMatch(/Email|emailed|by the schedule|on request|Recipients|Schedule|Next run/);
    expect(screen.queryAllByRole("link")).toEqual([]);
    expect(screen.queryByRole("navigation", { name: "Main" })).toBeNull();

    // The door and nothing else: one counted view, the list, the newest issue.
    expect(asked()).toEqual([LINK, `${LINK}/report`, `${LINK}/report/issues/${NEW_ISSUE}`]);
    expect(strangers).toEqual([]);
    for (const request of fake.sent) {
      expect(request.method).toBe("GET");
      expect(request.headers[WORKSPACE_HEADER.toLowerCase()]).toBeUndefined();
      expect(request.headers[PASSWORD_HEADER.toLowerCase()]).toBeUndefined();
    }
    expect(app.router.state.location.href).toBe(PAGE);
    expect(document.title).toBe(`Shared: ${REPORT_NAME}`);
    expect(document.body.textContent).not.toContain(TOKEN);
  });

  it("keeps the chosen issue in the URL", async () => {
    const { user, app, asked } = open(PAGE, LINK);
    const [, older] = await issueButtons();
    await user.click(older!);
    await waitFor(() => expect(app.router.state.location.href).toBe(`${PAGE}?issue=${OLD_ISSUE}`));
    expect(await screen.findByRole("heading", { level: 2, name: "2026-11-30 to 2026-12-06" })).toBeTruthy();
    expect((await issueButtons()).map((b) => b.getAttribute("aria-current"))).toEqual([null, "true"]);
    expect(within(screen.getByRole("region", { name: "About this issue" })).getByText("2026-11-30 to 2026-12-06 (7 full days, UTC)")).toBeTruthy();
    // Choosing an issue reads that issue; it is not another view of the link.
    expect(asked()).toEqual([LINK, `${LINK}/report`, `${LINK}/report/issues/${NEW_ISSUE}`, `${LINK}/report/issues/${OLD_ISSUE}`]);
    await user.click((await issueButtons())[0]!);
    await waitFor(() => expect(app.router.state.location.href).toBe(`${PAGE}?issue=${NEW_ISSUE}`));
    expect(await screen.findByRole("heading", { level: 2, name: "2026-12-07 to 2026-12-13" })).toBeTruthy();
  });

  it("opens the issue the URL names, and says when the report no longer keeps it", async () => {
    const first = open(`${PAGE}?issue=${OLD_ISSUE}`, LINK);
    expect(await screen.findByRole("heading", { level: 2, name: "2026-11-30 to 2026-12-06" })).toBeTruthy();
    expect(first.asked()).toEqual([LINK, `${LINK}/report`, `${LINK}/report/issues/${OLD_ISSUE}`]);
    first.app.unmount();

    // An id that is not in the door's list is not sent on: nothing but the list is asked.
    const gone = "ffffffff-0000-4000-8000-00000000dead";
    for (const named of [gone, "../../shares", "x y"]) {
      const { asked, user, app } = open(`${PAGE}?issue=${encodeURIComponent(named)}`, LINK);
      expect((await screen.findByRole("alert")).textContent).toBe("This issue is not part of the report (any more). Choose one from the list.");
      expect((await issueButtons()).map((b) => b.getAttribute("aria-current"))).toEqual([null, null]);
      expect(screen.queryByRole("group", { name: "Downloads" })).toBeNull();
      expect(asked()).toEqual([LINK, `${LINK}/report`]);
      // The list is still there to choose from, and the message goes with the choice.
      await user.click((await issueButtons())[0]!);
      expect(await screen.findByRole("group", { name: "Downloads" })).toBeTruthy();
      expect(screen.queryByRole("alert")).toBeNull();
      app.unmount();
    }
  });

  it("says so when the report has no issue yet", async () => {
    const { asked } = open(PAGE, LINK, { issues: [], report: { asset: null, source: "Historian", days: 30 } });
    expect(await screen.findByText("This report has no issue yet.")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Shared report" }).textContent).toContain("Last 30 full days (UTC) · covers: source Historian");
    expect(screen.queryByRole("list", { name: "Issues, newest first" })).toBeNull();
    expect(screen.queryByRole("group", { name: "Downloads" })).toBeNull();
    expect(asked()).toEqual([LINK, `${LINK}/report`]);
  });

  it("downloads both files through the door, with the password, under the API's names", async () => {
    const secret = "pässwört 100%";
    const { fake, user, strangers } = open(PAGE, LINK, { password: secret });
    const saved = downloads();
    await user.type(await screen.findByLabelText("Password"), secret);
    await user.click(screen.getByRole("button", { name: "Open" }));
    const group = within(await screen.findByRole("group", { name: "Downloads" }));
    await user.click(group.getByRole("button", { name: /Download PDF/ }));
    await waitFor(() => expect(saved).toEqual(["plant-a-weekly-2026-12-13.pdf"]));
    await user.click(group.getByRole("button", { name: /Download CSV/ }));
    await waitFor(() => expect(saved).toEqual(["plant-a-weekly-2026-12-13.pdf", "plant-a-weekly-2026-12-13.csv"]));

    const files = fake.sent.filter((r) => /\.(pdf|csv)$/.test(r.url));
    expect(files.map((r) => r.url)).toEqual([`${LINK}/report/issues/${NEW_ISSUE}/report.pdf`, `${LINK}/report/issues/${NEW_ISSUE}/series.csv`]);
    // Fetched, not linked: each carries the password, percent-encoded, and names no workspace.
    for (const request of files) {
      expect(request.method).toBe("GET");
      expect(request.headers[PASSWORD_HEADER.toLowerCase()]).toBe(encodeURIComponent(secret));
      expect(request.headers[WORKSPACE_HEADER.toLowerCase()]).toBeUndefined();
      expect(request.headers["x-tabayyun-request"]).toBe("1");
    }
    // So does every other request after the form, the list and the issue included.
    const afterForm = fake.sent.filter((r) => r.headers[PASSWORD_HEADER.toLowerCase()] !== undefined).map((r) => r.url);
    expect(afterForm).toEqual([LINK, `${LINK}/report`, `${LINK}/report/issues/${NEW_ISSUE}`, ...files.map((r) => r.url)]);
    expect(document.body.querySelector(`a[href*="${TOKEN}"]`)).toBeNull();
    expect(strangers).toEqual([]);

    // The older issue's files are the older issue's.
    await user.click((await issueButtons())[1]!);
    await screen.findByRole("heading", { level: 2, name: "2026-11-30 to 2026-12-06" });
    await user.click(within(screen.getByRole("group", { name: "Downloads" })).getByRole("button", { name: /Download CSV/ }));
    await waitFor(() => expect(saved.at(-1)).toBe("plant-a-weekly-2026-12-06.csv"));
    expect(fake.sent.at(-1)!.url).toBe(`${LINK}/report/issues/${OLD_ISSUE}/series.csv`);
  });

  it("says when a download fails, and the message does not follow to another issue", async () => {
    const { fake, user } = open(PAGE, LINK);
    const saved = downloads();
    fake.refuseFile = () => json({ detail: "share not found" }, 404);
    await user.click(await screen.findByRole("button", { name: /Download PDF/ }));
    expect((await screen.findByRole("alert")).textContent).toBe("Could not download the file: this issue is no longer kept, or the share has ended. Reload the page.");
    expect(saved).toEqual([]);
    // A rate limit says how long to wait.
    fake.refuseFile = () => new Response(JSON.stringify({ detail: "rate_limited" }), { status: 429, headers: { "Retry-After": "42" } });
    await user.click(screen.getByRole("button", { name: /Download CSV/ }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("Could not download the file: Too many attempts. Try again in 42 seconds."));

    // Another issue is chosen: the failure was the other issue's and is gone.
    await user.click((await issueButtons())[1]!);
    await screen.findByRole("heading", { level: 2, name: "2026-11-30 to 2026-12-06" });
    expect(screen.queryByRole("alert")).toBeNull();
    // The next attempt that works takes the message of a failed one away.
    await user.click(screen.getByRole("button", { name: /Download PDF/ }));
    await screen.findByRole("alert");
    fake.refuseFile = null;
    await user.click(screen.getByRole("button", { name: /Download PDF/ }));
    await waitFor(() => expect(saved).toEqual(["plant-a-weekly-2026-12-06.pdf"]));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows the one refusal page for a report that was deleted, and says when an issue went meanwhile", async () => {
    const dead = open(PAGE, LINK, { refuse: () => json({ detail: "share not found" }, 404) });
    expect(await screen.findByRole("heading", { level: 1, name: "Nothing to show" })).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Shared report" })).toBeNull();
    dead.app.unmount();

    // The list named an issue that the report dropped before it was read.
    const [newest] = SHARED_ISSUES;
    const listed = { issues: [{ id: newest!.id, window_start: newest!.window_start, window_end: newest!.window_end, generated_at: newest!.generated_at }] };
    const { asked } = open(PAGE, LINK, { issues: [], report: listed });
    expect((await screen.findByRole("alert")).textContent).toBe("Could not load the issue: this issue is no longer kept, or the share has ended. Reload the page.");
    expect(screen.queryByRole("group", { name: "Downloads" })).toBeNull();
    expect(asked()).toEqual([LINK, `${LINK}/report`, `${LINK}/report/issues/${NEW_ISSUE}`]);
  });
});

describe("shares.report: the grant page and the lists", () => {
  const GRANT = grant({ id: "50000000-0000-4000-8000-0000000000b1", resource_type: "report", resource_name: REPORT_NAME, scope: {} });
  const BASE = `/api/shared/${GRANT.id}`;

  it("reads a report grant inside the shell, with its issues and both downloads", async () => {
    const { fake, user, app, asked } = open(`/shared/${GRANT.id}?issue=${OLD_ISSUE}`, BASE, { summary: { ...REPORT_SUMMARY, expires_at: null } });
    const saved = downloads();
    const banner = await screen.findByTestId("share-banner");
    expect(within(banner).getByRole("heading", { level: 1 }).textContent).toBe(REPORT_NAME);
    expect(banner.textContent).toContain("From workspace Plant North · read-only · no expiry");
    expect(await screen.findByRole("heading", { level: 2, name: "2026-11-30 to 2026-12-06" })).toBeTruthy();
    expect((await issueButtons()).map((b) => b.getAttribute("aria-current"))).toEqual([null, "true"]);
    expect(screen.getByRole("navigation", { name: "Main" })).toBeTruthy();
    expect(document.title).toBe(`Shared: ${REPORT_NAME}`);

    const group = within(screen.getByRole("group", { name: "Downloads" }));
    await user.click(group.getByRole("button", { name: /Download PDF/ }));
    await user.click(group.getByRole("button", { name: /Download CSV/ }));
    await waitFor(() => expect(saved).toEqual(["plant-a-weekly-2026-12-06.pdf", "plant-a-weekly-2026-12-06.csv"]));
    await user.click((await issueButtons())[0]!);
    await waitFor(() => expect(app.router.state.location.href).toBe(`/shared/${GRANT.id}?issue=${NEW_ISSUE}`));
    // The grant door, as the signed-in caller: no password, and no route of the workspace.
    expect(asked()).toEqual([
      BASE,
      `${BASE}/report`,
      `${BASE}/report/issues/${OLD_ISSUE}`,
      `${BASE}/report/issues/${OLD_ISSUE}/report.pdf`,
      `${BASE}/report/issues/${OLD_ISSUE}/series.csv`,
      `${BASE}/report/issues/${NEW_ISSUE}`,
    ]);
    expect(fake.sent.every((r) => r.headers[PASSWORD_HEADER.toLowerCase()] === undefined)).toBe(true);
  });

  it("names a report grant in Shared with me", async () => {
    stubFetch((url) => {
      if (url === "/api/shared-with-me") return { items: [GRANT] };
      throw new Error(`unexpected ${url}`);
    });
    renderApp("/shared");
    expect(await screen.findByText(/Single series, findings lists, overviews and reports that an admin/)).toBeTruthy();
    const [item] = within(await screen.findByRole("list", { name: "Shared with me" })).getAllByRole("listitem");
    expect(within(item!).getByRole("link", { name: `Report: ${REPORT_NAME}` }).getAttribute("href")).toBe(`/shared/${GRANT.id}`);
    expect(item!.textContent).toContain(SENTENCE);
    expect(item!.textContent).toContain("From workspace Plant North · shared to you · no expiry");
  });

  it("names report shares in the inventory, and how one ended", async () => {
    const live = share({ id: "50000000-0000-4000-8000-0000000000c1", resource_type: "report", resource_id: REPORT_ID, resource_name: REPORT_NAME, scope: {} });
    const ended = share({
      id: "50000000-0000-4000-8000-0000000000c2",
      resource_type: "report",
      resource_id: "bbbbbbbb-0000-0000-0000-00000000dead",
      resource_name: null,
      scope: {},
      subject: { type: "user", id: NED.id, name: "Ned" },
      expires_at: null,
      state: "resource_deleted",
      ended_at: "2026-12-10T00:00:00Z",
    });
    stubFetch(adminRoute(adminState()));
    withShares({ shares: [live, ended] });
    const user = userEvent.setup();
    renderApp("/admin?tab=shares");
    expect(await screen.findByText(/Single series, findings lists, overviews and reports of this workspace/)).toBeTruthy();
    const cells = (row: HTMLElement) => within(row).getAllByRole("cell").map((c) => c.textContent);
    const rows = within(await screen.findByRole("table", { name: "Shares" })).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(1);
    expect(cells(rows[0]!).slice(0, 3)).toEqual([`Report: ${REPORT_NAME}`, "Link", SENTENCE]);
    expect(within(rows[0]!).getByRole("button", { name: `Revoke: Report: ${REPORT_NAME}, Link` })).toBeTruthy();

    await user.selectOptions(screen.getByLabelText("Show"), "ended");
    await waitFor(() => expect(within(screen.getByRole("table", { name: "Shares" })).getAllByRole("row").slice(1)).toHaveLength(1));
    const gone = within(screen.getByRole("table", { name: "Shares" })).getAllByRole("row")[1]!;
    expect(cells(gone).slice(0, 3)).toEqual(["Report", "Ned", SENTENCE]);
    expect(cells(gone)).toContain("report deleted");
    expect(within(gone).queryByRole("button", { name: /Revoke/ })).toBeNull();
  });
});
