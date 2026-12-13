// Fixtures of the reports pages' tests (spec 048).
import type { Report, ReportIssue, ReportIssueDetail } from "../reports";
import { overview, PI_ID, SOURCES } from "./overviewFake";

export { PI_ID, SOURCES };
export const REPORT_ID = "bbbbbbbb-0000-0000-0000-000000000001";
export const OTHER_ID = "bbbbbbbb-0000-0000-0000-000000000002";
export const ISSUE_ID = "ffffffff-0000-0000-0000-000000000001";
export const OLD_ISSUE_ID = "ffffffff-0000-0000-0000-000000000002";

export function issue(overrides: Partial<ReportIssue> = {}): ReportIssue {
  return {
    id: ISSUE_ID,
    report_id: REPORT_ID,
    trigger: "schedule",
    window_start: "2026-12-07",
    window_end: "2026-12-13",
    mail_status: "sent",
    mail_error: null,
    mail_sent_at: "2026-12-14T06:00:09Z",
    created_at: "2026-12-14T06:00:03Z",
    ...overrides,
  };
}

export function report(overrides: Partial<Report> = {}): Report {
  return {
    id: REPORT_ID,
    name: "Plant A, weekly",
    days: 7,
    asset: "plant/a",
    source_id: null,
    source_name: null,
    schedule: "0 6 * * 1",
    recipients: ["ops@example.org", "boss@example.org"],
    enabled: true,
    next_run_at: "2026-12-21T06:00:00Z",
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    last_issue: issue(),
    ...overrides,
  };
}

/** An issue with its stored numbers: the overview fixture for the issue's window. */
export function issueDetail(overrides: Partial<ReportIssueDetail> = {}): ReportIssueDetail {
  return {
    ...issue(),
    content: {
      version: 1,
      report: { name: "Plant A, weekly", days: 7, asset: "plant/a", source: null },
      workspace: "Plant A",
      generated_at: "2026-12-14T06:00:03Z",
      overview: overview({ window: { days: 7, start: "2026-12-07", end: "2026-12-13" } }),
      series: { total: 9950, listed: 5000, rows: [] },
    },
    ...overrides,
  };
}

export const bodyOf = (init?: RequestInit): unknown => (init?.body ? JSON.parse(String(init.body)) : null);
