import { useMutation, useQuery } from "@tanstack/react-query";
import { Link, useParams } from "@tanstack/react-router";
import { ApiError } from "../../api";
import { buttonClass } from "../../components/Brand";
import { saveFile } from "../../download";
import { formatLocalTime, formatNumber } from "../../format";
import { mailInFlight, reportKeys, reportsApi, type ReportFile, type ReportIssueDetail } from "../../reports";
import { ErrorLine, panelClass } from "../admin/ui";
import { FindingsPerDay } from "../overview/FindingsChart";
import { SourcesStrip } from "../overview/Sources";
import { ScoreTiles } from "../overview/Tiles";
import { WorstSeries } from "../overview/Worst";
import { mutedClass } from "../suites/parts";
import { MadeText, MailBadge } from "./parts";

/** `/reports/:id/issues/:issueId`: one issue as a page, drawn from what it stored when it was
 * made (spec 048): the overview's tiles, worst series, findings and sources, and the PDF and
 * the CSV to download. Nothing here links into the live workspace, which may have moved on. */
export function ReportIssuePage() {
  const { reportId, issueId } = useParams({ from: "/_app/reports/$reportId/issues/$issueId" });
  const issue = useQuery({
    queryKey: reportKeys.issue(reportId, issueId),
    queryFn: () => reportsApi.issue(reportId, issueId),
    refetchInterval: (q) => (mailInFlight(q.state.data) ? 5000 : false),
  });

  if (issue.isPending) return <p>Loading the issue…</p>;
  if (issue.isError) {
    const missing = issue.error instanceof ApiError && issue.error.status === 404;
    return missing ? (
      <p role="alert">This issue does not exist (any more). A report keeps its newest 30 issues.</p>
    ) : (
      <ErrorLine error={issue.error} prefix="Could not load the issue" />
    );
  }
  const data = issue.data;
  const { content } = data;
  const { overview } = content;
  return (
    <section aria-labelledby="issue-heading" className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="issue-heading" className="break-all text-lg font-semibold">
          {content.report.name}: {data.window_start} to {data.window_end}
        </h1>
        <Link to="/reports/$reportId" params={{ reportId }} className="text-sm underline">
          Back to the report
        </Link>
      </div>
      <Facts issue={data} />
      <Downloads reportId={reportId} issueId={issueId} />
      {overview.series.scored === 0 ? (
        <p>No series was scored in this window.</p>
      ) : (
        <>
          <p className={`text-sm ${mutedClass}`}>
            {formatNumber(overview.series.scored)} of {formatNumber(overview.series.total)} series scored
            {content.series.listed < content.series.total &&
              `; the CSV lists the ${formatNumber(content.series.listed)} with the lowest overall score`}
          </p>
          <ScoreTiles tiles={overview.tiles} days={overview.window.days} />
          <WorstSeries worst={overview.worst} plain />
        </>
      )}
      <FindingsPerDay findings={overview.findings} plain />
      <SourcesStrip sources={overview.sources} plain />
    </section>
  );
}

/** What the issue covers and what became of its email. */
function Facts({ issue }: { issue: ReportIssueDetail }) {
  const { report, workspace } = issue.content;
  const filters = [report.asset && `asset path starts with ${report.asset}`, report.source && `source ${report.source.name ?? report.source.id}`].filter(Boolean);
  const rows: [string, React.ReactNode][] = [
    ["Workspace", workspace ?? "—"],
    ["Window", `${issue.window_start} to ${issue.window_end} (${report.days} full days, UTC)`],
    ["Covers", <span className="break-all">{filters.length ? filters.join("; ") : "The whole workspace"}</span>],
    ["Made", <MadeText issue={issue} />],
    [
      "Email",
      <>
        <MailBadge status={issue.mail_status} />
        {issue.mail_sent_at && <span className={`ml-2 text-xs ${mutedClass}`}>{formatLocalTime(issue.mail_sent_at)}</span>}
        {issue.mail_error && <span className="mt-1 block break-all text-red-700 dark:text-red-400">{issue.mail_error}</span>}
      </>,
    ],
  ];
  return (
    <section aria-label="About this issue" className={`${panelClass} space-y-2`}>
      <dl className="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-[8rem_1fr]">
        {rows.map(([label, value]) => (
          <div key={label} className="contents">
            <dt className={mutedClass}>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      <p className={`text-xs ${mutedClass}`}>
        These are the numbers as they were when the issue was made; later changes in the workspace do not change them.
      </p>
    </section>
  );
}

/** The issue's two files. They are fetched with the workspace's header and then saved, as the
 * other downloads of the app are. */
function Downloads({ reportId, issueId }: { reportId: string; issueId: string }) {
  const download = useMutation({
    mutationFn: (kind: ReportFile) => reportsApi.file(reportId, issueId, kind),
    onSuccess: ({ blob, name }) => saveFile(name, blob),
  });
  return (
    <div className="space-y-2">
      <div role="group" aria-label="Downloads" className="flex flex-wrap items-center gap-2">
        <button type="button" className={buttonClass} disabled={download.isPending} onClick={() => download.mutate("pdf")}>
          {/* One child: a button lays its children out as a row, which drops the blank between them. */}
          <span>
            Download PDF <span className={`font-normal ${mutedClass}`}>(the summary)</span>
          </span>
        </button>
        <button type="button" className={buttonClass} disabled={download.isPending} onClick={() => download.mutate("csv")}>
          {/* One child: a button lays its children out as a row, which drops the blank between them. */}
          <span>
            Download CSV <span className={`font-normal ${mutedClass}`}>(one row per series)</span>
          </span>
        </button>
      </div>
      <ErrorLine error={download.error} prefix="Could not download the file" />
    </div>
  );
}
