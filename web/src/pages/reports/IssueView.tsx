import { useMutation } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { buttonClass } from "../../components/Brand";
import { saveFile } from "../../download";
import { formatNumber } from "../../format";
import { coversWords, type ReportContent, type ReportFile } from "../../reports";
import { ErrorLine, panelClass } from "../admin/ui";
import { FindingsPerDay } from "../overview/FindingsChart";
import { SourcesStrip } from "../overview/Sources";
import { ScoreTiles } from "../overview/Tiles";
import { WorstSeries } from "../overview/Worst";
import { mutedClass } from "../suites/parts";

/** A labelled fact about an issue. */
export type IssueFact = [label: string, value: ReactNode];

type IssueViewProps = {
  /** The issue's days, both included (UTC). */
  windowStart: string;
  windowEnd: string;
  /** What the issue stored when it was made. */
  content: ReportContent;
  /** Facts after the workspace, the window and what the issue covers: who reads the issue
   * decides what else it says (the reports page: what made it and its email; a share: when). */
  facts: IssueFact[];
  /** Fetch one of the issue's two files, with the name to save it under. */
  file: (kind: ReportFile) => Promise<{ blob: Blob; name: string }>;
  /** A failed download in words; the reports page's line when not given. */
  downloadError?: (error: unknown) => ReactNode;
};

/** One issue of a report, drawn from what it stored when it was made (spec 048): what it
 * covers, its two files, and the overview's tiles, worst series, findings and sources in
 * their plain mode. Nothing here links into the live workspace, which may have moved on, so
 * the same view serves the reports page and a share of the report (spec 049). */
export function IssueView({ windowStart, windowEnd, content, facts, file, downloadError }: IssueViewProps) {
  const { overview } = content;
  return (
    <>
      <Facts windowStart={windowStart} windowEnd={windowEnd} content={content} more={facts} />
      <Downloads file={file} renderError={downloadError} />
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
    </>
  );
}

/** What the issue covers, and what its reader is told besides. */
function Facts({ windowStart, windowEnd, content, more }: Pick<IssueViewProps, "windowStart" | "windowEnd" | "content"> & { more: IssueFact[] }) {
  const { report, workspace } = content;
  const rows: IssueFact[] = [
    ["Workspace", workspace ?? "—"],
    ["Window", `${windowStart} to ${windowEnd} (${report.days} full days, UTC)`],
    ["Covers", <span className="break-all">{coversWords(report.asset, report.source ? (report.source.name ?? report.source.id) : null)}</span>],
    ...more,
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

/** The issue's two files. They are fetched with the headers their door needs (the workspace's,
 * or a share link's password) and then saved, as the other downloads of the app are. */
function Downloads({ file, renderError }: { file: IssueViewProps["file"]; renderError?: (error: unknown) => ReactNode }) {
  const download = useMutation({
    mutationFn: (kind: ReportFile) => file(kind),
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
      {renderError ? download.error && renderError(download.error) : <ErrorLine error={download.error} prefix="Could not download the file" />}
    </div>
  );
}
