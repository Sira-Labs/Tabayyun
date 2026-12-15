import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { dialogs } from "../pages/admin/ui";
import type { Report } from "../reports";
import { json, renderApp, stubFetch } from "./helpers";
import { ISSUE_ID, OLD_ISSUE_ID, REPORT_ID, bodyOf, issue, issueDetail, report } from "./reportsFake";
import { asRole } from "./sourcesFake";

afterEach(() => vi.restoreAllMocks());

const NEW_ISSUE = "ffffffff-0000-0000-0000-000000000009";
type Sent = { method: string; url: string; body: unknown };

/** A fake backend for one report; `generate` answers "Generate now" and "Generate and send". */
function backend(stored: Report = report(), generate?: (send: boolean) => unknown) {
  const sent: Sent[] = [];
  const base = `/api/reports/${stored.id}`;
  let issues = [
    issue(),
    issue({ id: OLD_ISSUE_ID, trigger: "manual", window_start: "2026-11-30", window_end: "2026-12-06", mail_status: "failed", mail_error: "550 5.1.1 mailbox unavailable", mail_sent_at: null, created_at: "2026-12-07T09:30:00Z" }),
  ];
  const route = (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (method !== "GET") sent.push({ method, url, body: bodyOf(init) });
    if (url === base && method === "GET") return stored;
    if (url === base && method === "DELETE") return new Response(null, { status: 204 });
    if (url === `${base}/issues` && method === "GET") return { items: issues, next_cursor: null };
    if (url === `${base}/issues` && method === "POST") {
      const send = (bodyOf(init) as { send: boolean }).send;
      if (generate) return generate(send);
      const made = issueDetail({ id: NEW_ISSUE, trigger: "manual", mail_status: send ? "sent" : "none", mail_sent_at: null, created_at: "2026-12-14T10:00:00Z" });
      issues = [made, ...issues];
      return json(made, 201);
    }
    if (url === "/api/reports?limit=100") return { items: [], next_cursor: null };
    throw new Error(`unexpected ${method} ${url}`);
  };
  return { route, sent };
}

describe("reports.detail", () => {
  it("shows the definition and the issues with trigger, window, email and the error of a failed one", async () => {
    stubFetch(backend().route, asRole("viewer"));
    renderApp(`/reports/${REPORT_ID}`);
    expect(await screen.findByRole("heading", { level: 1, name: "Plant A, weekly" })).toBeTruthy();
    const definition = within(screen.getByRole("region", { name: "Definition" }));
    expect(definition.getByText("Last 7 full days (UTC, ending yesterday)")).toBeTruthy();
    expect(definition.getByText("asset path starts with plant/a")).toBeTruthy();
    expect(definition.getByText("Mondays at 06:00 UTC")).toBeTruthy();
    expect(definition.getByText("0 6 * * 1")).toBeTruthy();
    expect(definition.getByText("ops@example.org, boss@example.org")).toBeTruthy();

    const table = await screen.findByRole("table", { name: "Issues, newest first" });
    const rows = within(table).getAllByRole("row").slice(1) as HTMLElement[];
    const cells = (row: HTMLElement) => within(row).getAllByRole("cell").map((c) => c.textContent);
    expect(cells(rows[0]!)).toEqual(["2026-12-07 to 2026-12-13", "2026-12-14 09:00:03 UTC+03:00 by the schedule", "emailed2026-12-14 09:00:09 UTC+03:00"]);
    expect(cells(rows[1]!)).toEqual(["2026-11-30 to 2026-12-06", "2026-12-07 12:30:00 UTC+03:00 on request", "email failed550 5.1.1 mailbox unavailable"]);
    expect(within(rows[0]!).getByRole("link", { name: "2026-12-07 to 2026-12-13" }).getAttribute("href")).toBe(
      `/reports/${REPORT_ID}/issues/${ISSUE_ID}`,
    );
    // A viewer reads; the actions are for admins.
    expect(screen.queryByRole("button", { name: "Generate now" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Edit" })).toBeNull();
    // So is sharing the report (spec 049).
    expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
  });

  it("generates an issue now and lists it", async () => {
    const { route, sent } = backend();
    stubFetch(route, asRole("admin"));
    const user = userEvent.setup();
    renderApp(`/reports/${REPORT_ID}`);
    await user.click(await screen.findByRole("button", { name: "Generate now" }));
    // An admin also shares the report; the dialog is `shares.report.test.tsx`'s.
    expect(screen.getByRole("button", { name: "Share" }).getAttribute("aria-haspopup")).toBe("dialog");
    const made = await screen.findByRole("link", { name: "the issue of 2026-12-07 to 2026-12-13" });
    expect(made.getAttribute("href")).toBe(`/reports/${REPORT_ID}/issues/${NEW_ISSUE}`);
    expect(sent).toEqual([{ method: "POST", url: `/api/reports/${REPORT_ID}/issues`, body: { send: false } }]);
    const table = screen.getByRole("table", { name: "Issues, newest first" });
    await waitFor(() => expect(within(table).getAllByRole("row")).toHaveLength(4));
    expect(within(within(table).getAllByRole("row")[1]!).getByText("not emailed")).toBeTruthy();
  });

  it("generates and sends, and says so while the email is on its way", async () => {
    const queued = issueDetail({ id: NEW_ISSUE, trigger: "manual", mail_status: "queued", mail_sent_at: null });
    const { route, sent } = backend(report(), () => json(queued, 201));
    stubFetch(route, asRole("admin"));
    const user = userEvent.setup();
    renderApp(`/reports/${REPORT_ID}`);
    await user.click(await screen.findByRole("button", { name: "Generate and send" }));
    expect(await screen.findByText(/its email is on its way/)).toBeTruthy();
    expect(sent[0]!.body).toEqual({ send: true });
  });

  it("does not offer to send a report without recipients, and explains a refusal", async () => {
    const { route } = backend(report({ recipients: [] }), () => json({ detail: [{ field: "send", message: "the report has no recipients" }] }, 422));
    stubFetch(route, asRole("admin"));
    renderApp(`/reports/${REPORT_ID}`);
    const send = (await screen.findByRole("button", { name: "Generate and send" })) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    expect(send.getAttribute("aria-describedby")).toBe("report-send-hint");
    expect(screen.getByText("Sending needs at least one recipient.")).toBeTruthy();
    expect(screen.getByText("None: issues are stored and not emailed.")).toBeTruthy();
  });

  it("deletes the report after a confirmation and returns to the list", async () => {
    const { route, sent } = backend();
    stubFetch(route, asRole("admin"));
    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
    const user = userEvent.setup();
    const { router } = renderApp(`/reports/${REPORT_ID}`);
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    expect(confirm).toHaveBeenCalledWith('Delete the report "Plant A, weekly" and its issues?');
    expect(sent).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/reports"));
    expect(sent).toEqual([{ method: "DELETE", url: `/api/reports/${REPORT_ID}`, body: null }]);
  });

  it("says when the report is gone", async () => {
    stubFetch(() => json({ detail: "not found" }, 404), asRole("viewer"));
    renderApp(`/reports/${REPORT_ID}`);
    expect(await screen.findByText("This report does not exist (any more).")).toBeTruthy();
  });
});
