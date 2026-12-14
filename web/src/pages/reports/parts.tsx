// Building blocks of the reports pages (spec 048).
import { formatLocalTime } from "../../format";
import { mailWords, triggerWords, type MailStatus, type ReportIssue } from "../../reports";
import { mutedClass } from "../suites/parts";

const MAIL_CLASS: Record<MailStatus, string> = {
  none: "bg-slate-100 text-slate-800 dark:bg-slate-800 dark:text-slate-200",
  queued: "bg-sky-100 text-sky-900 dark:bg-sky-950 dark:text-sky-200",
  sent: "bg-emerald-100 text-emerald-900 dark:bg-emerald-950 dark:text-emerald-200",
  failed: "bg-red-100 text-red-900 dark:bg-red-950 dark:text-red-200",
  skipped: "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200",
};

/** What became of an issue's email, as a label. */
export function MailBadge({ status }: { status: MailStatus }) {
  return <span className={`rounded px-2 py-0.5 text-xs font-medium ${MAIL_CLASS[status] ?? ""}`}>{mailWords(status)}</span>;
}

/** An issue's window: "2026-12-07 to 2026-12-13". */
export function windowText(issue: Pick<ReportIssue, "window_start" | "window_end">): string {
  return `${issue.window_start} to ${issue.window_end}`;
}

/** When an issue was made and by what. */
export function MadeText({ issue }: { issue: Pick<ReportIssue, "created_at" | "trigger"> }) {
  return (
    <>
      {formatLocalTime(issue.created_at)} <span className={mutedClass}>{triggerWords(issue.trigger)}</span>
    </>
  );
}
