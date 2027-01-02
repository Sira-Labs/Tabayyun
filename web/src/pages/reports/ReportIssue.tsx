import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "@tanstack/react-router";
import { ApiError } from "../../api";
import { NotLicensed } from "../../components/Licence";
import { formatLocalTime } from "../../format";
import { featureNotLicensed } from "../../licence";
import { mailInFlight, reportKeys, reportsApi } from "../../reports";
import { ErrorLine } from "../admin/ui";
import { mutedClass } from "../suites/parts";
import { IssueView, type IssueFact } from "./IssueView";
import { MadeText, MailBadge } from "./parts";

/** `/reports/:id/issues/:issueId`: one issue as a page (spec 048): what made it and what
 * became of its email, and `IssueView`, which draws it from what it stored. */
export function ReportIssuePage() {
  const { reportId, issueId } = useParams({ from: "/_app/reports/$reportId/issues/$issueId" });
  const issue = useQuery({
    queryKey: reportKeys.issue(reportId, issueId),
    queryFn: () => reportsApi.issue(reportId, issueId),
    refetchInterval: (q) => (mailInFlight(q.state.data) ? 5000 : false),
  });

  if (issue.isPending) return <p>Loading the issue…</p>;
  if (issue.isError) {
    const notLicensed = featureNotLicensed(issue.error);
    if (notLicensed) return <NotLicensed feature={notLicensed} />;
    const missing = issue.error instanceof ApiError && issue.error.status === 404;
    return missing ? (
      <p role="alert">This issue does not exist (any more). A report keeps its newest 30 issues.</p>
    ) : (
      <ErrorLine error={issue.error} prefix="Could not load the issue" />
    );
  }
  const data = issue.data;
  const facts: IssueFact[] = [
    ["Made", <MadeText issue={data} />],
    [
      "Email",
      <>
        <MailBadge status={data.mail_status} />
        {data.mail_sent_at && <span className={`ml-2 text-xs ${mutedClass}`}>{formatLocalTime(data.mail_sent_at)}</span>}
        {data.mail_error && <span className="mt-1 block break-all text-red-700 dark:text-red-400">{data.mail_error}</span>}
      </>,
    ],
  ];
  return (
    <section aria-labelledby="issue-heading" className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="issue-heading" className="break-all text-lg font-semibold">
          {data.content.report.name}: {data.window_start} to {data.window_end}
        </h1>
        <Link to="/reports/$reportId" params={{ reportId }} className="text-sm underline">
          Back to the report
        </Link>
      </div>
      <IssueView
        windowStart={data.window_start}
        windowEnd={data.window_end}
        content={data.content}
        facts={facts}
        file={(kind) => reportsApi.file(reportId, issueId, kind)}
      />
    </section>
  );
}
