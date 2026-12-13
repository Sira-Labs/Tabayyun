import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { json, renderApp, stubFetch } from "./helpers";
import { emptyOverview } from "./overviewFake";
import { ISSUE_ID, REPORT_ID, issueDetail } from "./reportsFake";
import { asRole } from "./sourcesFake";

afterEach(() => vi.restoreAllMocks());

const BASE = `/api/reports/${REPORT_ID}/issues/${ISSUE_ID}`;
const PATH = `/reports/${REPORT_ID}/issues/${ISSUE_ID}`;

function file(name: string, type: string): Response {
  return new Response("x", { status: 200, headers: { "Content-Type": type, "Content-Disposition": `attachment; filename="${name}"` } });
}

/** A fake backend of one issue; the two files answer with the API's file names. */
function backend(detail = issueDetail()) {
  const asked: string[] = [];
  const route = (url: string) => {
    asked.push(url);
    if (url === BASE) return detail;
    if (url === `${BASE}/report.pdf`) return file("plant-a-weekly-2026-12-13.pdf", "application/pdf");
    if (url === `${BASE}/series.csv`) return file("plant-a-weekly-2026-12-13.csv", "text/csv");
    throw new Error(`unexpected ${url}`);
  };
  return { route, asked };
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

describe("reports.issue", () => {
  it("draws the issue from its stored content with the overview's parts", async () => {
    stubFetch(backend().route, asRole("viewer"));
    renderApp(PATH);
    expect(await screen.findByRole("heading", { level: 1, name: "Plant A, weekly: 2026-12-07 to 2026-12-13" })).toBeTruthy();
    const facts = within(screen.getByRole("region", { name: "About this issue" }));
    expect(facts.getByText("Plant A")).toBeTruthy();
    expect(facts.getByText("2026-12-07 to 2026-12-13 (7 full days, UTC)")).toBeTruthy();
    expect(facts.getByText("asset path starts with plant/a")).toBeTruthy();
    expect(facts.getByText("by the schedule")).toBeTruthy();
    expect(facts.getByText("emailed")).toBeTruthy();
    expect(screen.getByText("9,950 of 10,000 series scored; the CSV lists the 5,000 with the lowest overall score")).toBeTruthy();

    // The overview's tiles, worst list, findings and sources, fed from the content.
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual(
      expect.arrayContaining(["Worst series", "New findings per day", "Sources"]),
    );
    const worst = screen.getByRole("table", { name: "Worst series, lowest value first" });
    expect(within(worst).getByText("Feeder 5 flow")).toBeTruthy();
    // A copy: its series are named, not linked into the live workspace.
    expect(within(worst).queryByRole("link")).toBeNull();
    expect(within(screen.getByRole("list", { name: "Sources and their health" })).getByText(/Historian/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Back to the report" }).getAttribute("href")).toBe(`/reports/${REPORT_ID}`);
  });

  it("downloads the PDF and the CSV under the names the API gives", async () => {
    const { route, asked } = backend();
    stubFetch(route, asRole("viewer"));
    const saved = downloads();
    const user = userEvent.setup();
    renderApp(PATH);
    const group = within(await screen.findByRole("group", { name: "Downloads" }));
    await user.click(group.getByRole("button", { name: /Download PDF/ }));
    await waitFor(() => expect(saved).toEqual(["plant-a-weekly-2026-12-13.pdf"]));
    await user.click(group.getByRole("button", { name: /Download CSV/ }));
    await waitFor(() => expect(saved).toEqual(["plant-a-weekly-2026-12-13.pdf", "plant-a-weekly-2026-12-13.csv"]));
    expect(asked.filter((url) => url !== BASE)).toEqual([`${BASE}/report.pdf`, `${BASE}/series.csv`]);
  });

  it("says when no series was scored, and shows a failed email with its reason", async () => {
    const detail = issueDetail({ mail_status: "failed", mail_error: "550 5.1.1 mailbox unavailable", mail_sent_at: null });
    detail.content.overview = { ...emptyOverview(), window: { days: 7, start: "2026-12-07", end: "2026-12-13" } };
    detail.content.series = { total: 0, listed: 0, rows: [] };
    stubFetch(backend(detail).route, asRole("viewer"));
    renderApp(PATH);
    expect(await screen.findByText("No series was scored in this window.")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Worst series" })).toBeNull();
    const facts = within(screen.getByRole("region", { name: "About this issue" }));
    expect(facts.getByText("email failed")).toBeTruthy();
    expect(facts.getByText("550 5.1.1 mailbox unavailable")).toBeTruthy();
    expect(screen.getByRole("group", { name: "Downloads" })).toBeTruthy();
  });

  it("says when the issue is gone, and when a download fails", async () => {
    stubFetch(() => json({ detail: "not found" }, 404), asRole("viewer"));
    const first = renderApp(PATH);
    expect(await screen.findByText(/This issue does not exist \(any more\)/)).toBeTruthy();
    first.unmount();

    stubFetch((url) => (url === BASE ? issueDetail() : json({ detail: "boom" }, 500)), asRole("viewer"));
    const user = userEvent.setup();
    renderApp(PATH);
    await user.click(await screen.findByRole("button", { name: /Download PDF/ }));
    expect(await screen.findByText("Could not download the file: boom")).toBeTruthy();
  });
});
