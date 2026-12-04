import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { WORKSPACE_HEADER } from "../workspace";
import { json, renderApp, stubFetch } from "./helpers";
import { overview } from "./overviewFake";
import { MEMBER } from "./sourcesFake";
import { door, grant, sharedFinding, summary } from "./sharesFake";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

const SERIES_GRANT = grant();
const TEAM_GRANT = grant({
  id: "50000000-0000-4000-8000-0000000000a2",
  resource_type: "overview",
  resource_name: null,
  scope: { days: 7 },
  via: "team",
  team: "Contractors",
  expires_at: "2027-01-01T00:00:00Z",
});
const BASE = `/api/shared/${SERIES_GRANT.id}`;

describe("shared.withme", () => {
  it("has a place in the navigation and lists the caller's grants", async () => {
    stubFetch((url) => {
      if (url === "/api/shared-with-me") return { items: [SERIES_GRANT, TEAM_GRANT] };
      throw new Error(`unexpected ${url}`);
    });
    renderApp("/shared");
    expect(await screen.findByRole("heading", { level: 1, name: "Shared with me" })).toBeTruthy();
    const link = within(screen.getByRole("navigation", { name: "Main" })).getByRole("link", { name: "Shared with me" });
    expect(link.getAttribute("href")).toBe("/shared");
    expect(link.getAttribute("aria-current")).toBe("page");

    const [series, team] = within(await screen.findByRole("list", { name: "Shared with me" })).getAllByRole("listitem");
    expect(within(series!).getByRole("link", { name: "F-12" }).getAttribute("href")).toBe(`/shared/${SERIES_GRANT.id}`);
    expect(series!.textContent).toContain(
      "The raw values of the series with its profile and findings, from 2026-01-01 09:00:00 UTC+03:00 to 2026-01-01 15:00:00 UTC+03:00.",
    );
    expect(series!.textContent).toContain("From workspace Plant North · shared to you · no expiry");
    expect(within(team!).getByRole("link", { name: "Overview" }).getAttribute("href")).toBe(`/shared/${TEAM_GRANT.id}`);
    expect(team!.textContent).toContain("The workspace's overview of the last 7 days.");
    expect(team!.textContent).toContain("shared through the team Contractors · expires 2027-01-01 03:00:00 UTC+03:00");
  });

  it("says so when nothing is shared", async () => {
    stubFetch((url) => (url === "/api/shared-with-me" ? { items: [] } : json({ detail: "not found" }, 404)));
    renderApp("/shared");
    expect(await screen.findByText("Nothing has been shared with you yet.")).toBeTruthy();
    expect(screen.queryByRole("list", { name: "Shared with me" })).toBeNull();
  });

  it("reads a grant through its door, inside the shell", async () => {
    const { fake, route } = door(BASE, { findings: [sharedFinding(1)] });
    const fetchFn = stubFetch((url, init) => route(url, init) ?? json({ detail: "not found" }, 404));
    const user = userEvent.setup();
    renderApp(`/shared/${SERIES_GRANT.id}`);
    const banner = await screen.findByTestId("share-banner");
    expect(banner.textContent).toContain("From workspace Plant North · read-only · expires 2027-01-01 03:00:00 UTC+03:00");
    expect(screen.getByTestId("share-scope").textContent).toContain("The raw values of the series");
    await screen.findByTestId("series-chart");
    await screen.findByText("Gap number 1");
    expect(within(screen.getByRole("region", { name: "Shared series" })).getByRole("region", { name: "Profile" })).toBeTruthy();
    // Inside the shell: the navigation is there, and a way back to the list.
    expect(screen.getByRole("navigation", { name: "Main" })).toBeTruthy();
    expect(screen.getAllByRole("link", { name: "Shared with me" }).map((a) => a.getAttribute("href"))).toEqual(["/shared", "/shared"]);
    // The grant door, as the signed-in caller; nothing of the workspace's own routes.
    expect(fake.sent.map((r) => r.url.split("?")[0]).sort()).toEqual([BASE, `${BASE}/chart`, `${BASE}/findings`, `${BASE}/profile`, `${BASE}/series`]);
    const urls = fetchFn.mock.calls.map((c) => String(c[0]));
    expect(urls.some((u) => u.startsWith("/api/series") || u.startsWith("/api/findings") || u.startsWith("/api/share/"))).toBe(false);
    expect(fake.sent.every((r) => r.headers["x-tabayyun-share-password"] === undefined)).toBe(true);
    expect(document.title).toBe("Shared: F-12");
    await user.click(screen.getAllByRole("link", { name: "Shared with me" })[1]!);
    await waitFor(() => expect(document.title).not.toBe("Shared: F-12"));
  });

  it("shows the one refusal page for a share that is not the caller's, has ended or is a link's", async () => {
    stubFetch((url) => (url.startsWith("/api/shared/") ? json({ detail: "share not found" }, 404) : json({ detail: "not found" }, 404)));
    const app = renderApp("/shared/50000000-0000-4000-8000-00000000dead");
    expect(await screen.findByRole("heading", { level: 1, name: "Nothing to show" })).toBeTruthy();
    expect(screen.getByText("This link does not work. It may have expired or been revoked.")).toBeTruthy();
    // Inside the shell, and not the login page.
    expect(screen.getByRole("navigation", { name: "Main" })).toBeTruthy();
    expect(app.router.state.location.pathname).toBe("/shared/50000000-0000-4000-8000-00000000dead");
    expect(screen.queryByTestId("share-banner")).toBeNull();
  });

  it("goes to the login page when the session is gone, as every signed-in page does", async () => {
    stubFetch((url) => (url.startsWith("/api/shared/") ? json({ detail: "not signed in" }, 401) : json({ detail: "not found" }, 404)));
    const app = renderApp(`/shared/${SERIES_GRANT.id}`);
    await waitFor(() => expect(app.router.state.location.pathname).toBe("/login"));
  });

  it("lists and reads for a member without any workspace", async () => {
    const overviewDoor = door(`/api/shared/${TEAM_GRANT.id}`, {
      summary: summary({ resource_type: "overview", resource_name: null, scope: { days: 7 }, window: null, expires_at: null }),
      overview: overview(),
    });
    const fetchFn = stubFetch(
      (url, init) => {
        if (url === "/api/shared-with-me") return { items: [TEAM_GRANT] };
        return overviewDoor.route(url, init) ?? json({ detail: "not found" }, 404);
      },
      { me: MEMBER, workspaces: [] },
    );
    const user = userEvent.setup();
    const app = renderApp("/shared");
    // Not "No workspace yet": the list.
    const list = await screen.findByRole("list", { name: "Shared with me" });
    expect(screen.queryByRole("heading", { name: "No workspace yet" })).toBeNull();
    await user.click(within(list).getByRole("link", { name: "Overview" }));
    await waitFor(() => expect(app.router.state.location.pathname).toBe(`/shared/${TEAM_GRANT.id}`));
    expect((await screen.findByTestId("share-banner")).textContent).toContain("no expiry");
    expect(within(await screen.findByRole("region", { name: "Shared overview" })).getByRole("table", { name: "Worst series, lowest value first" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "No workspace yet" })).toBeNull();
    // Without a workspace no request names one.
    for (const call of fetchFn.mock.calls) {
      expect(new Headers((call[1] as RequestInit | undefined)?.headers).get(WORKSPACE_HEADER)).toBeNull();
    }
    // Every other page still says that there is no workspace.
    await user.click(within(screen.getByRole("navigation", { name: "Main" })).getByRole("link", { name: "Findings" }));
    expect(await screen.findByRole("heading", { name: "No workspace yet" })).toBeTruthy();
  });
});
