import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { ApiError } from "../../api";
import { buttonClass } from "../../components/Brand";
import { NotLicensed } from "../../components/Licence";
import { formatLocalTime } from "../../format";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { featureNotLicensed, licenceRefusal, refusalText } from "../../licence";
import { ADMINS_ONLY, filterWords, mailInFlight, reportKeys, reportsApi, windowWords, type Report, type ReportIssue } from "../../reports";
import type { Page } from "../../types";
import { ErrorLine, dangerButtonClass, dialogs, linkButtonClass, panelClass } from "../admin/ui";
import { ShareButton } from "../share/ShareDialog";
import { ScheduleText, mutedClass } from "../suites/parts";
import { MadeText, MailBadge, windowText } from "./parts";

/** `/reports/:id`: a report's definition, making an issue now, and its issues with what
 * became of their emails (spec 048). Viewers see everything but the actions; admins also
 * share the report (spec 049). */
export function ReportDetail() {
  const { reportId } = useParams({ from: "/_app/reports/$reportId" });
  const role = useWorkspaceRole();
  const report = useQuery({ queryKey: reportKeys.detail(reportId), queryFn: () => reportsApi.get(reportId) });

  if (report.isPending) return <p>Loading report…</p>;
  if (report.isError) {
    const notLicensed = featureNotLicensed(report.error);
    if (notLicensed) return <NotLicensed feature={notLicensed} />;
    const missing = report.error instanceof ApiError && report.error.status === 404;
    return missing ? <p role="alert">This report does not exist (any more).</p> : <ErrorLine error={report.error} prefix="Could not load the report" />;
  }
  const r = report.data;
  return (
    <section aria-labelledby="report-heading" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="report-heading" className="flex flex-wrap items-baseline gap-2 break-all text-lg font-semibold">
          {r.name}
          {!r.enabled && <span className={`text-sm font-normal ${mutedClass}`}>(disabled)</span>}
        </h1>
        <div className="flex flex-wrap items-center gap-3">
          {/* Workspace admins only; the dialog says what a reader will see (spec 049). */}
          <ShareButton target={{ type: "report", reportId: r.id, name: r.name }} />
          <Link to="/reports" className="text-sm underline">
            All reports
          </Link>
        </div>
      </div>
      <Definition report={r} />
      {atLeast(role, "admin") && <Actions report={r} />}
      <Issues reportId={r.id} />
    </section>
  );
}

/** Window, filters, schedule and recipients. */
function Definition({ report }: { report: Report }) {
  const rows: [string, React.ReactNode][] = [
    ["Window", `${windowWords(report.days)} (UTC, ending yesterday)`],
    ["Covers", <span className="break-all">{filterWords(report)}</span>],
    [
      "Schedule",
      <>
        <ScheduleText schedule={report.schedule} />
        {report.schedule && <code className={`ml-2 text-xs ${mutedClass}`}>{report.schedule}</code>}
      </>,
    ],
    ["Next run", report.next_run_at ? formatLocalTime(report.next_run_at) : report.schedule && !report.enabled ? "— (disabled)" : "—"],
    [
      "Recipients",
      report.recipients.length ? (
        <span className="break-all">{report.recipients.join(", ")}</span>
      ) : (
        <span className={mutedClass}>None: issues are stored and not emailed.</span>
      ),
    ],
  ];
  return (
    <section aria-labelledby="report-definition-heading" className={`${panelClass} space-y-2`}>
      <h2 id="report-definition-heading" className="font-semibold">
        Definition
      </h2>
      <dl className="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-[8rem_1fr]">
        {rows.map(([label, value]) => (
          <div key={label} className="contents">
            <dt className={mutedClass}>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

/** What a failed "Generate" means for the user. */
export function generateErrorText(error: unknown): string | null {
  if (!error) return null;
  // The licence stopped naming reports while the page was open (spec 095): also a 403, and
  // not one about the caller's role.
  const refusal = licenceRefusal(error);
  if (refusal) return `${refusalText(refusal)}.`;
  if (error instanceof ApiError && error.status === 403) return ADMINS_ONLY;
  if (error instanceof ApiError && error.status === 422) {
    return "This report has no recipients, so there is no one to send it to. Edit the report and add an address.";
  }
  return `Could not make the report: ${error instanceof Error ? error.message : String(error)}`;
}

/** Generate now, generate and send, edit and delete (workspace admins). */
function Actions({ report }: { report: Report }) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const generate = useMutation({
    mutationFn: (send: boolean) => reportsApi.generate(report.id, send),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: reportKeys.issues(report.id) });
      void client.invalidateQueries({ queryKey: reportKeys.detail(report.id) });
      void client.invalidateQueries({ queryKey: reportKeys.list });
    },
  });
  const remove = useMutation({
    mutationFn: () => reportsApi.remove(report.id),
    onSuccess: () => {
      client.removeQueries({ queryKey: reportKeys.detail(report.id) });
      // The list must not show the deleted report while it reloads.
      client.setQueryData<Page<Report>>(
        reportKeys.list,
        (page) => page && { ...page, items: page.items.filter((row) => row.id !== report.id) },
      );
      void client.invalidateQueries({ queryKey: reportKeys.list });
      void navigate({ to: "/reports" });
    },
  });
  const nobody = report.recipients.length === 0;
  const generateError = generateErrorText(generate.error);

  return (
    <section aria-labelledby="report-actions-heading" className={`${panelClass} space-y-3`}>
      <h2 id="report-actions-heading" className="font-semibold">
        Actions
      </h2>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className={buttonClass} disabled={generate.isPending} onClick={() => generate.mutate(false)}>
          Generate now
        </button>
        <button
          type="button"
          className={buttonClass}
          disabled={generate.isPending || nobody}
          aria-describedby={nobody ? "report-send-hint" : undefined}
          onClick={() => generate.mutate(true)}
        >
          Generate and send
        </button>
        <Link to="/reports/$reportId/edit" params={{ reportId: report.id }} className={linkButtonClass}>
          Edit
        </Link>
        <button
          type="button"
          className={dangerButtonClass}
          disabled={remove.isPending}
          onClick={() => dialogs.confirm(`Delete the report "${report.name}" and its issues?`) && remove.mutate()}
        >
          Delete
        </button>
      </div>
      {nobody && (
        <p id="report-send-hint" className={`text-sm ${mutedClass}`}>
          Sending needs at least one recipient.
        </p>
      )}
      {generate.isPending && <p role="status">Making the report…</p>}
      {generate.data && (
        <p className="text-sm" aria-live="polite">
          Made:{" "}
          <Link
            to="/reports/$reportId/issues/$issueId"
            params={{ reportId: report.id, issueId: generate.data.id }}
            className="font-medium underline"
          >
            the issue of {windowText(generate.data)}
          </Link>
          {generate.data.mail_status === "queued" && " (its email is on its way)"}
        </p>
      )}
      {generateError && (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          {generateError}
        </p>
      )}
      <ErrorLine error={remove.error} prefix="Could not delete the report" />
    </section>
  );
}

/** The report's issues, newest first: window, when and by what it was made, and its email. */
function Issues({ reportId }: { reportId: string }) {
  const issues = useQuery({
    queryKey: reportKeys.issues(reportId),
    queryFn: () => reportsApi.issues(reportId),
    // An email that is on its way ends as sent, failed or skipped: look again until it has.
    refetchInterval: (q) => ((q.state.data?.items ?? []).some(mailInFlight) ? 5000 : false),
  });
  const items = issues.data?.items ?? [];
  return (
    <section aria-labelledby="report-issues-heading" className="space-y-2">
      <h2 id="report-issues-heading" className="font-semibold">
        Issues
      </h2>
      {issues.isPending && <p>Loading issues…</p>}
      <ErrorLine error={issues.error} prefix="Could not load the issues" />
      {issues.isSuccess && items.length === 0 && (
        <p className={`text-sm ${mutedClass}`}>No issue yet. An issue holds the numbers as they were when it was made.</p>
      )}
      {items.length > 0 && (
        <div role="region" aria-label="Issues, newest first" tabIndex={0} className="overflow-x-auto rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
          <table className="w-full text-left text-sm">
            <caption className="sr-only">Issues, newest first</caption>
            <thead className="bg-slate-100 text-xs uppercase tracking-wide text-slate-700 dark:bg-slate-800 dark:text-slate-300">
              <tr>
                <th scope="col" className="p-2">Window</th>
                <th scope="col" className="p-2">Made</th>
                <th scope="col" className="p-2">Email</th>
              </tr>
            </thead>
            <tbody>
              {items.map((issue) => (
                <IssueRow key={issue.id} reportId={reportId} issue={issue} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {items.length > 0 && <p className={`text-xs ${mutedClass}`}>A report keeps its newest 30 issues.</p>}
    </section>
  );
}

function IssueRow({ reportId, issue }: { reportId: string; issue: ReportIssue }) {
  return (
    <tr className="border-t border-slate-200 align-top dark:border-slate-800">
      <td className="p-2">
        <Link
          to="/reports/$reportId/issues/$issueId"
          params={{ reportId, issueId: issue.id }}
          className="font-medium underline-offset-2 hover:underline"
        >
          {windowText(issue)}
        </Link>
      </td>
      <td className="p-2 text-xs">
        <MadeText issue={issue} />
      </td>
      <td className="p-2 text-xs">
        <MailBadge status={issue.mail_status} />
        {issue.mail_sent_at && <span className={`ml-2 ${mutedClass}`}>{formatLocalTime(issue.mail_sent_at)}</span>}
        {issue.mail_error && <span className="mt-1 block break-all text-red-700 dark:text-red-400">{issue.mail_error}</span>}
      </td>
    </tr>
  );
}
