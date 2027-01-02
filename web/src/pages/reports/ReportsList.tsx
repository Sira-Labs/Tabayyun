import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { NotLicensed } from "../../components/Licence";
import { formatLocalTime } from "../../format";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { featureNotLicensed } from "../../licence";
import { mailInFlight, reportKeys, reportsApi, windowWords } from "../../reports";
import { ErrorLine } from "../admin/ui";
import { ScheduleText, mutedClass, primaryLink } from "../suites/parts";
import { MailBadge, windowText } from "./parts";

/** `/reports`: the workspace's quality reports with window, schedule, next run and the newest
 * issue with what became of its email (spec 048). */
export function ReportsList() {
  const role = useWorkspaceRole();
  const reports = useQuery({
    queryKey: reportKeys.list,
    queryFn: reportsApi.listAll,
    // An email that is on its way ends as sent, failed or skipped: look again until it has.
    refetchInterval: (q) => ((q.state.data?.items ?? []).some((r) => mailInFlight(r.last_issue)) ? 5000 : false),
  });
  const items = reports.data?.items ?? [];
  const notLicensed = featureNotLicensed(reports.error);

  return (
    <section aria-labelledby="reports-heading" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="reports-heading" className="text-lg font-semibold">
          Reports
        </h1>
        {atLeast(role, "admin") && (
          <Link to="/reports/new" className={primaryLink}>
            New report
          </Link>
        )}
      </div>
      {reports.isPending && <p>Loading reports…</p>}
      {notLicensed ? <NotLicensed feature={notLicensed} /> : <ErrorLine error={reports.error} prefix="Could not load reports" />}
      {reports.isSuccess && items.length === 0 && (
        <p className={mutedClass}>
          No reports yet. A report is the overview of the last full days as PDF and CSV, made on request or on a schedule
          and emailed to the addresses it names.
        </p>
      )}
      {items.length > 0 && (
        <div role="region" aria-label="Reports, newest first" tabIndex={0} className="overflow-x-auto rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
          <table className="w-full text-left text-sm">
            <caption className="sr-only">Reports, newest first</caption>
            <thead className="bg-slate-100 text-xs uppercase tracking-wide text-slate-700 dark:bg-slate-800 dark:text-slate-300">
              <tr>
                <th scope="col" className="p-2">Name</th>
                <th scope="col" className="p-2">Window</th>
                <th scope="col" className="p-2">Schedule</th>
                <th scope="col" className="hidden p-2 sm:table-cell">Next run</th>
                <th scope="col" className="p-2">Newest issue</th>
                <th scope="col" className="p-2">State</th>
              </tr>
            </thead>
            <tbody>
              {items.map((report) => (
                <tr key={report.id} className="border-t border-slate-200 dark:border-slate-800">
                  <td className="p-2">
                    <Link to="/reports/$reportId" params={{ reportId: report.id }} className="font-medium underline-offset-2 hover:underline">
                      {report.name}
                    </Link>
                  </td>
                  <td className="p-2">{windowWords(report.days)}</td>
                  <td className="p-2">
                    <ScheduleText schedule={report.schedule} />
                  </td>
                  <td className="hidden p-2 text-xs sm:table-cell">{report.next_run_at ? formatLocalTime(report.next_run_at) : "—"}</td>
                  <td className="p-2 text-xs">
                    {report.last_issue ? (
                      <span className="inline-flex flex-wrap items-center gap-2">
                        <Link
                          to="/reports/$reportId/issues/$issueId"
                          params={{ reportId: report.id, issueId: report.last_issue.id }}
                          className="underline-offset-2 hover:underline"
                        >
                          {windowText(report.last_issue)}
                        </Link>
                        <MailBadge status={report.last_issue.mail_status} />
                      </span>
                    ) : (
                      "—"
                    )}
                  </td>
                  <td className="p-2">{report.enabled ? "enabled" : <span className={mutedClass}>disabled</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
