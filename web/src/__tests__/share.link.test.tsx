import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { PASSWORD_HEADER } from "../shares";
import { WORKSPACE_HEADER, setWorkspaceId } from "../workspace";
import { json, renderApp, stubFetch } from "./helpers";
import { overview } from "./overviewFake";
import { FROM, H, TO, TOKEN, door, sharedFinding, summary, type DoorFake } from "./sharesFake";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

const BASE = `/api/share/${TOKEN}`;
const PATH = `/share/${TOKEN}`;

/** The link page on a door; any request that is not the door's fails the test's expectations. */
function open(overrides: Partial<DoorFake> = {}, path = PATH) {
  const { fake, route } = door(BASE, overrides);
  const strangers: string[] = [];
  const fetchFn = stubFetch((url, init) => {
    const out = route(url, init);
    if (out !== undefined) return out;
    strangers.push(url);
    return json({ detail: "not found" }, 404);
  });
  // A signed-in visitor of this browser has a workspace chosen: the door must not learn it.
  setWorkspaceId("w1");
  const user = userEvent.setup();
  const app = renderApp(path);
  const urls = () => fetchFn.mock.calls.map((call) => String(call[0]));
  return { fake, user, app, urls, strangers };
}

const SCOPE = "The raw values of the series with its profile and findings, from 2026-01-01 09:00:00 UTC+03:00 to 2026-01-01 15:00:00 UTC+03:00.";

describe("share.link", () => {
  it("opens a series share without a session and without navigation", async () => {
    const { fake, urls, strangers, app } = open({ findings: [sharedFinding(1), sharedFinding(2, { status: "acked", severity: "critical" })] });
    const banner = await screen.findByTestId("share-banner");
    expect(within(banner).getByRole("heading", { level: 1 }).textContent).toBe("F-12");
    expect(screen.getByTestId("share-scope").textContent).toBe(SCOPE);
    expect(banner.textContent).toContain("From workspace Plant North · read-only · expires 2027-01-01 03:00:00 UTC+03:00");
    await screen.findByTestId("series-chart");
    await screen.findByText("Gap number 2");

    // Nobody's session is asked for, and nothing of the product is around the share.
    expect(urls().some((u) => u.startsWith("/api/auth") || u.startsWith("/api/workspaces") || u.startsWith("/api/version"))).toBe(false);
    expect(strangers).toEqual([]);
    expect(urls().every((u) => u.startsWith(BASE))).toBe(true);
    expect(screen.queryByRole("navigation")).toBeNull();
    expect(screen.queryAllByRole("link")).toEqual([]);
    expect(app.router.state.location.pathname).toBe(PATH);
    // One `GET {door}`: the counted view.
    expect(fake.sent.filter((r) => r.url === BASE)).toHaveLength(1);
    // The requests are anonymous: the CSRF header, no workspace, no password.
    for (const request of fake.sent) {
      expect(request.method).toBe("GET");
      expect(request.headers["x-tabayyun-request"]).toBe("1");
      expect(request.headers[WORKSPACE_HEADER.toLowerCase()]).toBeUndefined();
      expect(request.headers[PASSWORD_HEADER.toLowerCase()]).toBeUndefined();
    }
    // The title names what is shared; the token is nowhere on the page.
    expect(document.title).toBe("Shared: F-12");
    expect(document.body.textContent).not.toContain(TOKEN);
    expect(document.title).not.toContain(TOKEN);

    // The series: unit and score, the profile, the findings with severity, check, window, status.
    const body = screen.getByRole("region", { name: "Shared series" });
    expect(body.textContent).toContain("UnitkW");
    expect(body.textContent).toContain("Score61.0");
    const profile = within(body).getByRole("region", { name: "Profile" });
    expect(profile.textContent).toContain("Median50.5");
    const findings = within(within(body).getByRole("region", { name: "Findings" })).getAllByRole("listitem");
    expect(findings).toHaveLength(2);
    expect(findings[1]!.textContent).toContain("critical");
    expect(findings[1]!.textContent).toContain("tby.gap");
    expect(findings[1]!.textContent).toContain("2026-01-01 10:00:00 UTC+03:00 · 1h · acked");
    expect(findings[1]!.textContent).toContain("Gap number 2");
    // No triage, no assignee, no download, no way into the workspace.
    expect(screen.queryByRole("button", { name: /Acknowledge|Mute|Resolve|Assign|Correct|Download|Export|Compare/ })).toBeNull();
    expect(screen.queryByText(/Sign in|Sign out/)).toBeNull();
  });

  it("keeps the chart inside the share's window", async () => {
    const { fake, user } = open({ findings: [sharedFinding(1)] });
    await screen.findByTestId("series-chart");
    // The first request names no range: the door chooses inside the scope.
    expect(Object.fromEntries(fake.charts[0]!)).toEqual({ width_px: "1200" });
    const bar = within(screen.getByRole("form", { name: "Range" }));
    expect((bar.getByLabelText("From") as HTMLInputElement).value).toBe("2026-01-01T09:00");
    expect((bar.getByLabelText("To") as HTMLInputElement).value).toBe("2026-01-01T15:00");

    // A preset is the end of what is shared.
    await user.click(bar.getByRole("button", { name: "1 h" }));
    await waitFor(() => expect(fake.charts).toHaveLength(2));
    expect(Object.fromEntries(fake.charts[1]!)).toEqual({ from: String(TO - H), to: String(TO), width_px: "1200" });

    // A range typed beyond the window is moved into it: nothing outside is asked for.
    await waitFor(() => expect((bar.getByLabelText("From") as HTMLInputElement).value).toBe("2026-01-01T14:00"));
    await user.clear(bar.getByLabelText("From"));
    await user.type(bar.getByLabelText("From"), "2025-12-31T00:00");
    await user.clear(bar.getByLabelText("To"));
    await user.type(bar.getByLabelText("To"), "2025-12-31T02:00");
    await user.click(bar.getByRole("button", { name: "Show" }));
    await waitFor(() => expect(fake.charts).toHaveLength(3));
    expect(Object.fromEntries(fake.charts[2]!)).toEqual({ from: String(FROM), to: String(FROM + 2 * H), width_px: "1200" });

    // Keys on the chart stay inside as well, and "All" is the window, not the series.
    await waitFor(() => expect((bar.getByLabelText("To") as HTMLInputElement).value).toBe("2026-01-01T11:00"));
    screen.getByTestId("series-chart").focus();
    await user.keyboard("{ArrowLeft}");
    await user.keyboard("-");
    await waitFor(() => expect(fake.charts.length).toBeGreaterThanOrEqual(4));
    await user.click(bar.getByRole("button", { name: "All" }));
    await waitFor(() => expect(Object.fromEntries(fake.charts.at(-1)!)).toEqual({ from: String(FROM), to: String(TO), width_px: "1200" }));
    for (const asked of fake.charts.slice(1)) {
      expect(Number(asked.get("from"))).toBeGreaterThanOrEqual(FROM);
      expect(Number(asked.get("to"))).toBeLessThanOrEqual(TO);
    }

    // "Back" returns to a range that was inside.
    const before = fake.charts.length;
    await user.click(bar.getByRole("button", { name: "Back" }));
    await waitFor(() => expect(fake.charts.length).toBeGreaterThanOrEqual(before));
    expect(Number(fake.charts.at(-1)!.get("from"))).toBeGreaterThanOrEqual(FROM);

    // A finding shows itself on the chart, inside the window.
    await user.click(screen.getByRole("button", { name: /Gap number 1/ }));
    await waitFor(() => expect(screen.getByRole("button", { name: /Gap number 1/ }).getAttribute("aria-current")).toBe("true"));
    expect(Number(fake.charts.at(-1)!.get("from"))).toBeGreaterThanOrEqual(FROM);
  });

  it("lists a findings share 50 at a time, with each finding's series", async () => {
    const all = Array.from({ length: 120 }, (_, i) => sharedFinding(i + 1, { series_name: i === 0 ? "Feeder 4 pressure" : "F-12" }));
    const { fake, user } = open({
      summary: summary({ resource_type: "findings", resource_name: null, scope: { filter: { status: ["open", "acked"], severity: ["high"] }, window: { last_days: 30 } } }),
      findings: all,
    });
    expect((await screen.findByRole("heading", { level: 1 })).textContent).toBe("Findings");
    expect(screen.getByTestId("share-scope").textContent).toBe(
      "Findings that are open or acknowledged, of severity high, of the last 30 days (now 2026-01-01 09:00:00 UTC+03:00 to 2026-01-01 15:00:00 UTC+03:00).",
    );
    const list = await screen.findByRole("list", { name: "Findings" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(50);
    expect(within(list).getAllByRole("listitem")[0]!.textContent).toContain("Feeder 4 pressure");
    expect(within(list).queryByRole("button")).toBeNull();
    expect(screen.getByText("50 findings shown, more to load.")).toBeTruthy();
    expect(document.title).toBe("Shared: Findings");

    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(within(list).getAllByRole("listitem")).toHaveLength(100));
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(() => expect(within(list).getAllByRole("listitem")).toHaveLength(120));
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(screen.getByText("120 findings shown.")).toBeTruthy();
    const pages = fake.sent.filter((r) => r.url.startsWith(`${BASE}/findings`)).map((r) => r.url);
    expect(pages).toEqual([`${BASE}/findings?limit=50`, `${BASE}/findings?cursor=50&limit=50`, `${BASE}/findings?cursor=100&limit=50`]);
    // A findings share asks for nothing of a series.
    expect(fake.sent.some((r) => /\/(series|chart|profile|overview)/.test(r.url.slice(BASE.length)))).toBe(false);
    expect(screen.queryAllByRole("link")).toEqual([]);
  });

  it("shows an overview share without a single link", async () => {
    const { fake } = open({ summary: summary({ resource_type: "overview", resource_name: null, scope: { days: 30 }, window: null }), overview: overview() });
    expect((await screen.findByRole("heading", { level: 1 })).textContent).toBe("Overview");
    expect(screen.getByTestId("share-scope").textContent).toBe("The workspace's overview of the last 30 days.");
    const body = await screen.findByRole("region", { name: "Shared overview" });
    expect(within(await within(body).findByRole("region", { name: "Scores" })).getAllByRole("listitem")).toHaveLength(8);
    const worst = within(body).getByRole("table", { name: "Worst series, lowest value first" });
    expect(worst.textContent).toContain("Feeder 4 pressure");
    expect(within(body).getByRole("region", { name: "New findings per day" }).textContent).toContain("Unresolved");
    expect(within(body).getByRole("list", { name: "Unresolved findings by severity" }).textContent).toContain("14");
    expect(within(body).getByRole("list", { name: "Sources and their health" }).textContent).toContain("Historian");
    expect(body.textContent).toContain("9,950 of 10,000 series scored");
    expect(screen.queryAllByRole("link")).toEqual([]);
    expect(document.title).toBe("Shared: Overview");
    expect(fake.sent.map((r) => r.url)).toEqual([BASE, `${BASE}/overview`]);
  });

  it("asks for a link's password, says when it is wrong, and sends it with every request", async () => {
    const secret = "pässwört 100%";
    const { fake, user, app, urls } = open({ password: secret });
    const heading = await screen.findByRole("heading", { level: 1, name: "This link has a password" });
    expect(heading).toBeTruthy();
    const field = screen.getByLabelText("Password") as HTMLInputElement;
    expect(field.type).toBe("password");
    expect(screen.queryByTestId("share-banner")).toBeNull();
    expect(document.title).not.toContain("F-12");
    // A 401 of the door is the form, never the login page.
    expect(app.router.state.location.pathname).toBe(PATH);

    await user.type(field, "not it");
    await user.click(screen.getByRole("button", { name: "Open" }));
    expect((await screen.findByRole("alert")).textContent).toBe("That is not the password.");
    expect(screen.getByLabelText("Password")).toBeTruthy();
    expect(app.router.state.location.pathname).toBe(PATH);

    await user.click(screen.getByRole("button", { name: "Show" }));
    expect((screen.getByLabelText("Password") as HTMLInputElement).type).toBe("text");
    await user.clear(screen.getByLabelText("Password"));
    await user.type(screen.getByLabelText("Password"), secret);
    await user.click(screen.getByRole("button", { name: "Open" }));
    expect((await screen.findByTestId("share-banner")).textContent).toContain("F-12");
    await screen.findByTestId("series-chart");
    await screen.findByText("No findings in what is shared.");

    // Percent-encoded, with each request after the first; kept in memory only.
    const sent = fake.sent.map((r) => r.headers[PASSWORD_HEADER.toLowerCase()]);
    expect(sent.slice(0, 2)).toEqual([undefined, encodeURIComponent("not it")]);
    expect(sent.slice(2).every((value) => value === encodeURIComponent(secret))).toBe(true);
    expect(sent.slice(2).length).toBeGreaterThanOrEqual(5);
    expect(encodeURIComponent(secret)).toBe("p%C3%A4ssw%C3%B6rt%20100%25");
    expect(JSON.stringify({ ...window.localStorage })).not.toContain("100%");
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain("100%");
    expect(urls().some((u) => u.includes("100"))).toBe(false);
    expect(urls().some((u) => u.startsWith("/api/auth"))).toBe(false);
    expect(app.router.state.location.pathname).toBe(PATH);
  });

  it("says when to try again after too many passwords, and after too many requests", async () => {
    const limited = () => new Response(JSON.stringify({ detail: "rate_limited" }), { status: 429, headers: { "Retry-After": "42", "Content-Type": "application/json" } });
    const first = open({ password: "correct horse" });
    await screen.findByLabelText("Password");
    first.fake.refuse = limited;
    await first.user.type(screen.getByLabelText("Password"), "a guess");
    await first.user.click(screen.getByRole("button", { name: "Open" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Too many attempts. Try again in 42 seconds.");
    // The form stays, and the right password opens once the limit is over.
    first.fake.refuse = null;
    await first.user.clear(screen.getByLabelText("Password"));
    await first.user.type(screen.getByLabelText("Password"), "correct horse");
    await first.user.click(screen.getByRole("button", { name: "Open" }));
    await screen.findByTestId("share-banner");
    first.app.unmount();

    // Without a password: a page that says when, and no login page.
    const second = open({ refuse: limited });
    expect(await screen.findByRole("heading", { level: 1, name: "Too many requests" })).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toBe("Too many attempts. Try again in 42 seconds.");
    expect(second.app.router.state.location.pathname).toBe(PATH);
    second.fake.refuse = null;
    await second.user.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByTestId("share-banner");
    expect(second.app.router.state.location.pathname).toBe(PATH);
  });

  it("shows the one refusal page for a dead link, whatever the door answers", async () => {
    const answers = [
      () => json({ detail: "share not found" }, 404),
      () => json({ detail: "not signed in" }, 401),
      () => json({ detail: "forbidden" }, 403),
      () => json({ detail: [{ loc: ["path", "token"], msg: "too long" }] }, 422),
    ];
    for (const refuse of answers) {
      const { app, urls, fake } = open({ refuse });
      expect((await screen.findByRole("heading", { level: 1 })).textContent).toBe("Nothing to show");
      expect(screen.getByText("This link does not work. It may have expired or been revoked.")).toBeTruthy();
      expect(fake.sent).toHaveLength(1);
      expect(app.router.state.location.pathname).toBe(PATH);
      expect(urls().some((u) => u.startsWith("/api/auth"))).toBe(false);
      expect(screen.queryByRole("navigation")).toBeNull();
      expect(screen.queryAllByRole("link")).toEqual([]);
      expect(document.body.textContent).not.toContain(TOKEN);
      app.unmount();
    }
  });

  it("says that it could not load, not that the link is dead, when the server fails", async () => {
    const { fake, user } = open({ refuse: () => new Response("upstream down", { status: 502 }) });
    expect((await screen.findByRole("alert")).textContent).toBe("upstream down");
    expect(screen.queryByText(/does not work/)).toBeNull();
    fake.refuse = null;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByTestId("share-banner");
  });

  it("says a part could not be read when the share ends while it is open", async () => {
    const { fake, user } = open({ summary: summary({ resource_type: "findings", resource_name: null, scope: { filter: { status: "all" }, window: null }, window: null }), findings: Array.from({ length: 60 }, (_, i) => sharedFinding(i)) });
    await screen.findByRole("button", { name: "Show more" });
    fake.refuse = () => json({ detail: "share not found" }, 404);
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Could not load the findings: this share can no longer be read. Reload the page.");
  });
});
