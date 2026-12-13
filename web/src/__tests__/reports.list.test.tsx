import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { renderApp, stubFetch } from "./helpers";
import { ISSUE_ID, OTHER_ID, REPORT_ID, issue, report } from "./reportsFake";
import { asRole } from "./sourcesFake";

const REPORTS = {
  items: [
    report(),
    report({
      id: OTHER_ID,
      name: "On request",
      days: 90,
      schedule: null,
      enabled: false,
      next_run_at: null,
      recipients: [],
      last_issue: null,
    }),
  ],
  next_cursor: null,
};

const route = (url: string) => {
  if (url === "/api/reports?limit=100") return REPORTS;
  throw new Error(`unexpected ${url}`);
};

describe("reports.list", () => {
  it("lists reports with window, schedule in words, next run, newest issue and its email", async () => {
    stubFetch(route, asRole("admin"));
    renderApp("/reports");
    const table = await screen.findByRole("table", { name: "Reports, newest first" });
    const rows = within(table).getAllByRole("row").slice(1) as HTMLElement[];
    const cells = (row: HTMLElement) => within(row).getAllByRole("cell").map((c) => c.textContent);

    expect(cells(rows[0] as HTMLElement)).toEqual([
      "Plant A, weekly",
      "Last 7 full days",
      "Mondays at 06:00 UTC",
      "2026-12-21 09:00:00 UTC+03:00",
      "2026-12-07 to 2026-12-13emailed",
      "enabled",
    ]);
    const first = within(rows[0] as HTMLElement);
    expect(first.getByRole("link", { name: "Plant A, weekly" }).getAttribute("href")).toBe(`/reports/${REPORT_ID}`);
    expect(first.getByRole("link", { name: "2026-12-07 to 2026-12-13" }).getAttribute("href")).toBe(
      `/reports/${REPORT_ID}/issues/${ISSUE_ID}`,
    );
    expect(cells(rows[1] as HTMLElement)).toEqual(["On request", "Last 90 full days", "Only on request", "—", "—", "disabled"]);

    expect(screen.getByRole("link", { name: "New report" }).getAttribute("href")).toBe("/reports/new");
    // The navigation has the page.
    const nav = within(screen.getByRole("navigation", { name: "Main" }));
    expect(nav.getByRole("link", { name: "Reports" }).getAttribute("href")).toBe("/reports");
  });

  it("shows an email that failed, and hides New report from those who may not write", async () => {
    stubFetch(() => ({ items: [report({ last_issue: issue({ mail_status: "failed", mail_error: "550 no" }) })], next_cursor: null }), asRole("editor"));
    renderApp("/reports");
    const table = await screen.findByRole("table");
    expect(within(table).getByText("email failed")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "New report" })).toBeNull();
  });

  it("follows the next page", async () => {
    stubFetch((url) => {
      if (url === "/api/reports?limit=100") return { items: [report()], next_cursor: "n1" };
      if (url === "/api/reports?limit=100&cursor=n1") return { items: [report({ id: OTHER_ID, name: "Second" })], next_cursor: null };
      throw new Error(`unexpected ${url}`);
    });
    renderApp("/reports");
    expect(await screen.findByRole("link", { name: "Second" })).toBeTruthy();
  });

  it("says when there are no reports, and shows a load error", async () => {
    stubFetch(() => ({ items: [], next_cursor: null }));
    const first = renderApp("/reports");
    expect(await screen.findByText(/No reports yet/)).toBeTruthy();
    first.unmount();
    stubFetch(() => new Response(JSON.stringify({ detail: "boom" }), { status: 500 }));
    renderApp("/reports");
    expect(await screen.findByText("Could not load reports: boom")).toBeTruthy();
  });
});
