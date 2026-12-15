// Quality reports (spec 048): types, API calls and the pure logic of the reports pages.
import { ApiError, allPages, apiBlob, apiGet, apiSend } from "./api";
import { fileNameOf } from "./download";
import { WINDOWS, type Overview, type WindowDays } from "./overview";
import { hasFiveFields, type SchedulePreset } from "./suiteSchedule";
import type { Page } from "./types";

export type MailStatus = "none" | "queued" | "sent" | "failed" | "skipped";
export type IssueTrigger = "schedule" | "manual";

/** One making of a report, without its numbers. */
export type ReportIssue = {
  id: string;
  report_id: string;
  trigger: IssueTrigger;
  /** Both days included, UTC. */
  window_start: string;
  window_end: string;
  mail_status: MailStatus;
  mail_error: string | null;
  mail_sent_at: string | null;
  created_at: string;
};

/** One series of an issue: its newest day in the window. */
export type ReportSeriesRow = {
  series_id: string;
  name: string;
  asset_path: string | null;
  unit: string | null;
  source: string | null;
  overall: number | null;
  open_findings: number;
  new_findings: number;
};

/** What an issue stored when it was made; never changed afterwards. */
export type ReportContent = {
  version: number;
  report: { name: string; days: number; asset: string | null; source: { id: string; name: string | null } | null };
  workspace: string | null;
  generated_at: string;
  overview: Overview;
  series: { total: number; listed: number; rows: ReportSeriesRow[] };
};

export type ReportIssueDetail = ReportIssue & { content: ReportContent };

export type Report = {
  id: string;
  name: string;
  days: WindowDays;
  asset: string | null;
  source_id: string | null;
  source_name: string | null;
  schedule: string | null;
  recipients: string[];
  enabled: boolean;
  next_run_at: string | null;
  created_at: string;
  updated_at: string;
  last_issue: ReportIssue | null;
};

/** A report as the API takes it. */
export type ReportBody = {
  name: string;
  days: number;
  asset: string | null;
  source_id: string | null;
  schedule: string | null;
  recipients: string[];
  enabled: boolean;
};

const base = (id: string) => `/api/reports/${encodeURIComponent(id)}`;
const issueBase = (id: string, issueId: string) => `${base(id)}/issues/${encodeURIComponent(issueId)}`;

export type ReportFile = "pdf" | "csv";
/** The last segment of an issue's file routes, of the reports API and of a share's door alike. */
export const REPORT_FILE_PATH: Record<ReportFile, string> = { pdf: "report.pdf", csv: "series.csv" };

export const reportsApi = {
  /** Every report of the workspace, newest first. */
  listAll: () => allPages<Report>((cursor) => `/api/reports?limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`),
  get: (id: string) => apiGet<Report>(base(id)),
  create: (body: ReportBody) => apiSend<Report>("POST", "/api/reports", body),
  update: (id: string, body: Partial<ReportBody>) => apiSend<Report>("PATCH", base(id), body),
  remove: (id: string) => apiSend<void>("DELETE", base(id)),
  /** The report's issues, newest first; a report keeps 30, which is one page. */
  issues: (id: string) => apiGet<Page<ReportIssue>>(`${base(id)}/issues`),
  issue: (id: string, issueId: string) => apiGet<ReportIssueDetail>(issueBase(id, issueId)),
  /** Make an issue now; with `send` it is emailed to the report's recipients. */
  generate: (id: string, send: boolean) => apiSend<ReportIssueDetail>("POST", `${base(id)}/issues`, { send }),
  /** An issue's PDF or CSV, with the file name the API gives it. */
  file: async (id: string, issueId: string, kind: ReportFile) => {
    const { blob, headers } = await apiBlob(`${issueBase(id, issueId)}/${REPORT_FILE_PATH[kind]}`);
    return { blob, name: fileNameOf(headers, REPORT_FILE_PATH[kind]) };
  },
};

/** Query keys of the reports pages; all start with `"reports"`. */
export const reportKeys = {
  all: ["reports"] as const,
  list: ["reports", "list"] as const,
  detail: (id: string) => ["reports", id, "detail"] as const,
  issues: (id: string) => ["reports", id, "issues"] as const,
  issue: (id: string, issueId: string) => ["reports", id, "issues", issueId] as const,
};

// ---- the form ----

export const MAX_NAME = 120;
export const MAX_ASSET = 200;
export const MAX_RECIPIENTS = 10;

/** A schedule the form offers with one click: a report fires at most once a day. */
export const REPORT_SCHEDULE_PRESETS: readonly SchedulePreset[] = [
  { label: "Mondays", cron: "0 6 * * 1" },
  { label: "Daily", cron: "0 6 * * *" },
  { label: "First of the month", cron: "0 6 1 * *" },
  { label: "Only on request", cron: "" },
];

/** The form's fields as the user types them. */
export type ReportFormModel = {
  name: string;
  days: WindowDays;
  asset: string;
  sourceId: string;
  schedule: string;
  /** One address per line. */
  recipients: string;
  enabled: boolean;
};

/** The form of a stored report, or of a new one: the last 7 days, on request. */
export function formOf(report?: Report): ReportFormModel {
  return {
    name: report?.name ?? "",
    days: report?.days ?? 7,
    asset: report?.asset ?? "",
    sourceId: report?.source_id ?? "",
    schedule: report?.schedule ?? "",
    recipients: (report?.recipients ?? []).join("\n"),
    enabled: report?.enabled ?? true,
  };
}

/** The addresses of the recipients field: one per line, trimmed, empty lines dropped. A line
 * with a comma or a space stays one entry, so the API refuses it at the field. */
export function parseRecipients(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line !== "");
}

/** The request body of a form. */
export function bodyOfForm(form: ReportFormModel): ReportBody {
  return {
    name: form.name.trim(),
    days: form.days,
    asset: form.asset.trim() || null,
    source_id: form.sourceId || null,
    schedule: form.schedule.trim().split(/\s+/).join(" ") || null,
    recipients: parseRecipients(form.recipients),
    enabled: form.enabled,
  };
}

/** The fields of `form` that differ from the stored report: the body of a PATCH. */
export function reportPatch(report: Report, form: ReportFormModel): Partial<ReportBody> {
  const body = bodyOfForm(form);
  const patch: Partial<ReportBody> = {};
  if (body.name !== report.name) patch.name = body.name;
  if (body.days !== report.days) patch.days = body.days;
  if (body.asset !== report.asset) patch.asset = body.asset;
  if (body.source_id !== report.source_id) patch.source_id = body.source_id;
  if (body.schedule !== report.schedule) patch.schedule = body.schedule;
  if (JSON.stringify(body.recipients.map((a) => a.toLowerCase())) !== JSON.stringify(report.recipients)) {
    patch.recipients = body.recipients;
  }
  if (body.enabled !== report.enabled) patch.enabled = body.enabled;
  return patch;
}

export const REPORT_FIELDS = ["name", "days", "asset", "source_id", "schedule", "recipients", "enabled"] as const;
export type ReportField = (typeof REPORT_FIELDS)[number];

/** A failed create or update, sorted by the form field it belongs to; `other` is what belongs
 * to none. */
export type ReportErrors = { fields: Partial<Record<ReportField, string>>; other: string | null };

/** What the form can tell without the API: a name, five cron fields, at most ten recipients. */
export function validateForm(form: ReportFormModel): Partial<Record<ReportField, string>> {
  const errors: Partial<Record<ReportField, string>> = {};
  const body = bodyOfForm(form);
  if (!body.name) errors.name = "Give the report a name.";
  if (!(WINDOWS as readonly number[]).includes(body.days)) errors.days = "Choose 7, 30 or 90 days.";
  if (body.schedule && !hasFiveFields(body.schedule)) {
    errors.schedule = "A schedule has five fields: minute, hour, day of month, month, weekday.";
  }
  if (body.recipients.length > MAX_RECIPIENTS) errors.recipients = `Give at most ${MAX_RECIPIENTS} addresses.`;
  return errors;
}

type FieldItem = { field?: string; message?: string; loc?: (string | number)[]; msg?: string };

export const NAME_TAKEN = "A report with this name already exists.";
export const ADMINS_ONLY = "Only workspace admins change reports.";

/** The API's answer to a refused report, by field: 409 `name_taken`, 422 `[{field, message}]`
 * (or FastAPI's `[{loc, msg}]` for a body of the wrong shape), 403 for a role below admin. */
export function reportErrors(error: unknown): ReportErrors {
  const out: ReportErrors = { fields: {}, other: null };
  if (!error) return out;
  if (!(error instanceof ApiError)) {
    out.other = error instanceof Error ? error.message : String(error);
    return out;
  }
  const detail = (error.body as { detail?: unknown } | null)?.detail;
  if (error.status === 409 && detail === "name_taken") {
    out.fields.name = NAME_TAKEN;
    return out;
  }
  if (error.status === 403) {
    out.other = ADMINS_ONLY;
    return out;
  }
  if (error.status !== 422 || !Array.isArray(detail)) {
    out.other = error.message;
    return out;
  }
  const rest: string[] = [];
  for (const item of detail as FieldItem[]) {
    const field = typeof item.field === "string" ? item.field : (item.loc ?? []).filter((p) => p !== "body").map(String)[0];
    const message = item.message ?? item.msg ?? "invalid";
    if ((REPORT_FIELDS as readonly unknown[]).includes(field)) {
      const key = field as ReportField;
      out.fields[key] = out.fields[key] ? `${out.fields[key]}; ${message}` : message;
    } else {
      rest.push(field === undefined ? message : `${field}: ${message}`);
    }
  }
  if (rest.length) out.other = rest.join("; ");
  return out;
}

// ---- words ----

/** "Last 7 full days". */
export function windowWords(days: number): string {
  return `Last ${days} full days`;
}

/** What a report or an issue is narrowed to, or that it covers the whole workspace; `source`
 * is the source's name, or its id when the name is gone. */
export function coversWords(asset: string | null, source: string | null): string {
  const parts: string[] = [];
  if (asset) parts.push(`asset path starts with ${asset}`);
  if (source) parts.push(`source ${source}`);
  return parts.length ? parts.join("; ") : "The whole workspace";
}

/** What a report is narrowed to, or that it covers the whole workspace. */
export function filterWords(report: Pick<Report, "asset" | "source_id" | "source_name">): string {
  return coversWords(report.asset, report.source_id ? (report.source_name ?? report.source_id) : null);
}

const MAIL_WORDS: Record<MailStatus, string> = {
  none: "not emailed",
  queued: "email queued",
  sent: "emailed",
  failed: "email failed",
  skipped: "email skipped",
};

/** An issue's email in words. */
export function mailWords(status: MailStatus): string {
  return MAIL_WORDS[status] ?? status;
}

/** "made by the schedule" or "made on request". */
export function triggerWords(trigger: IssueTrigger): string {
  return trigger === "schedule" ? "by the schedule" : "on request";
}

/** Whether an issue's email is still on its way, so its page should look again. */
export function mailInFlight(issue: Pick<ReportIssue, "mail_status"> | null | undefined): boolean {
  return issue?.mail_status === "queued";
}
