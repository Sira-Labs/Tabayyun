import { keepPreviousData, useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Suspense, lazy, useEffect, useState } from "react";
import { ApiError } from "../../api";
import { SeverityBadge } from "../../components/Badges";
import { buttonClass } from "../../components/Brand";
import type { InboxFinding } from "../../findingsInbox";
import { formatDuration, formatLocalTime, formatNumber } from "../../format";
import { coversWords, windowWords } from "../../reports";
import { aroundFinding, atLeastMin, findingRects, type ChartResponse, type Range } from "../../seriesChart";
import {
  DEAD_LINK,
  clampRange,
  doorKey,
  doorOf,
  doorRefusal,
  expiryWords,
  retryWords,
  scopeText,
  sharedHeading,
  type ShareSummary,
} from "../../shares";
import { panelClass } from "../admin/ui";
import { IssueView } from "../reports/IssueView";
import { FindingsPerDay } from "../overview/FindingsChart";
import { SourcesStrip } from "../overview/Sources";
import { ScoreTiles } from "../overview/Tiles";
import { WorstSeries } from "../overview/Worst";
import { ChartLegend, ProfilePanel, RangeBar, ScorePair, rangeOf, useRequestWidth } from "../SeriesDetail";

// uPlot loads with the first series share that is read, as on the series page.
const SeriesChart = lazy(() => import("../../components/chart/SeriesChart"));

const mutedClass = "text-slate-600 dark:text-slate-400";
// How many ranges "Back" remembers.
const BACK_DEPTH = 50;

/** What a reader's parts need to ask through the share's door. */
type DoorProps = { base: string; password: string | null };

/** The one page for a share that cannot be read, whatever the reason (ADR-0020). */
export function DeadShare() {
  return (
    <section aria-labelledby="dead-share-heading" className="space-y-2">
      <h1 id="dead-share-heading" className="text-lg font-semibold">
        Nothing to show
      </h1>
      <p>{DEAD_LINK}</p>
    </section>
  );
}

const SHARE_GONE = "this share can no longer be read. Reload the page.";
/** An issue's 404 does not tell whether the report dropped the issue or the share ended. */
const ISSUE_GONE = "this issue is no longer kept, or the share has ended. Reload the page.";

/** A part of a share that could not be loaded: a share that has ended meanwhile says so. */
function PartError({ error, prefix, gone = SHARE_GONE }: { error: unknown; prefix: string; gone?: string }) {
  if (!error) return null;
  const refusal = doorRefusal(error);
  const why =
    refusal.kind === "limited"
      ? retryWords(refusal.seconds)
      : refusal.kind === "error"
        ? refusal.message
        : error instanceof ApiError && error.status === 422
          ? error.message
          : gone;
  return (
    <p role="alert" className="text-sm text-red-700 dark:text-red-400">
      {prefix}: {why}
    </p>
  );
}

/** The page's title while a share is read: "Shared: {what}". Never the link's token. */
export function useShareTitle(what: string | null) {
  useEffect(() => {
    if (what === null) return;
    const before = document.title;
    document.title = `Shared: ${what}`;
    return () => {
      document.title = before;
    };
  }, [what]);
}

/** The banner: what is shared, by which workspace, read-only, until when. */
export function ShareBanner({ summary }: { summary: ShareSummary }) {
  return (
    <section
      aria-labelledby="share-heading"
      data-testid="share-banner"
      className="space-y-1 rounded-lg border border-sky-200 bg-sky-50 p-4 dark:border-sky-900 dark:bg-sky-950"
    >
      <p className="text-xs font-medium uppercase tracking-wide text-sky-900 dark:text-sky-200">Shared with you</p>
      <h1 id="share-heading" className="text-lg font-semibold [overflow-wrap:anywhere]">
        {sharedHeading(summary.resource_type, summary.resource_name)}
      </h1>
      <p data-testid="share-scope" className="[overflow-wrap:anywhere]">
        {scopeText(summary.resource_type, summary.scope, summary.window)}
      </p>
      <p className="text-sm text-slate-700 dark:text-slate-300">
        From workspace <span className="font-medium [overflow-wrap:anywhere]">{summary.workspace}</span> · read-only · {expiryWords(summary.expires_at)}
      </p>
    </section>
  );
}

/** The issue of a shared report a page's URL names (`?issue=`), and how the page changes it. */
export type IssueChoice = { issue: string | undefined; onIssue: (issueId: string) => void };

/** A share's content by its resource type, read through `base` (and with `password`, a
 * link's). Nothing in it is a link into the workspace or a triage control, and only a report
 * share has downloads: the two files of each of its issues. */
export function ShareBody({ base, password, summary, issue, onIssue }: DoorProps & IssueChoice & { summary: ShareSummary }) {
  if (summary.resource_type === "series") return <SeriesShare base={base} password={password} />;
  if (summary.resource_type === "findings") return <FindingsShare base={base} password={password} />;
  if (summary.resource_type === "report") return <ReportShare base={base} password={password} issue={issue} onIssue={onIssue} />;
  return <OverviewShare base={base} password={password} />;
}

/** A refusal (revoked, wrong password, rate limit) does not get better by asking again. */
const retryUnlessRefused = (count: number, error: Error) => !(error instanceof ApiError && error.status < 500) && count < 1;

/** The share's findings, 50 at a time. */
function useSharedFindings({ base, password }: DoorProps) {
  return useInfiniteQuery({
    queryKey: ["share", doorKey(base), "findings"],
    queryFn: ({ pageParam }) => doorOf(base, password).findings(pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
    retry: retryUnlessRefused,
  });
}

type FindingsProps = {
  findings: ReturnType<typeof useSharedFindings>;
  /** A findings share names each finding's series; a series share has one. */
  withSeries: boolean;
  selected?: string;
  /** A series share: show the finding on the chart. */
  onPick?: (finding: InboxFinding) => void;
};

function SharedFindings({ findings, withSeries, selected, onPick }: FindingsProps) {
  const items = findings.data?.pages.flatMap((p) => p.items) ?? [];
  const row = (f: InboxFinding) => (
    <>
      <span className="flex flex-wrap items-center gap-2">
        <SeverityBadge severity={f.severity} />
        <span className="font-mono text-xs [overflow-wrap:anywhere]">{f.check_id}</span>
        <span className={`text-xs ${mutedClass}`}>
          {formatLocalTime(f.window.start)} · {formatDuration(f.window.end - f.window.start)} · {f.status}
        </span>
      </span>
      {withSeries && <span className="text-xs font-medium [overflow-wrap:anywhere]">{f.series_name}</span>}
      <span className="[overflow-wrap:anywhere]">{f.summary}</span>
    </>
  );
  return (
    <section aria-labelledby="shared-findings-heading" className={panelClass}>
      <h2 id="shared-findings-heading" className="mb-2 text-base font-semibold">
        Findings
      </h2>
      <PartError error={findings.error} prefix="Could not load the findings" />
      {findings.isPending ? (
        <p className={`text-sm ${mutedClass}`}>Loading…</p>
      ) : items.length === 0 && !findings.error ? (
        <p className={`text-sm ${mutedClass}`}>No findings in what is shared.</p>
      ) : (
        <ul aria-label="Findings" className="divide-y divide-slate-200 dark:divide-slate-800">
          {items.map((f) => (
            <li key={f.id}>
              {onPick ? (
                <button
                  type="button"
                  aria-current={f.id === selected ? "true" : undefined}
                  onClick={() => onPick(f)}
                  className={`flex w-full flex-col gap-1 px-2 py-2 text-left text-sm hover:bg-slate-50 dark:hover:bg-slate-800 ${
                    f.id === selected ? "bg-sky-50 dark:bg-sky-950" : ""
                  }`}
                >
                  {row(f)}
                </button>
              ) : (
                <div className="flex flex-col gap-1 px-2 py-2 text-sm">{row(f)}</div>
              )}
            </li>
          ))}
        </ul>
      )}
      {items.length > 0 && (
        <p role="status" className={`mt-2 text-xs ${mutedClass}`}>
          {formatNumber(items.length)} {items.length === 1 ? "finding" : "findings"} shown{findings.hasNextPage ? ", more to load" : ""}.
        </p>
      )}
      {findings.hasNextPage && (
        <button type="button" className={`${buttonClass} mt-2`} disabled={findings.isFetchingNextPage} onClick={() => void findings.fetchNextPage()}>
          {findings.isFetchingNextPage ? "Loading…" : "Show more"}
        </button>
      )}
    </section>
  );
}

/** A series share: name, unit and score, the chart inside the share's window with its own
 * range bar, the profile and the findings. The range lives in the page, not in the URL. */
function SeriesShare({ base, password }: DoorProps) {
  const key = ["share", doorKey(base)];
  const { ref: sizer, width } = useRequestWidth();
  const [asked, setAsked] = useState<Range | null>(null);
  const [selected, setSelected] = useState<string | undefined>(undefined);
  const series = useQuery({ queryKey: [...key, "series"], queryFn: () => doorOf(base, password).series(), retry: retryUnlessRefused });
  const chart = useQuery({
    queryKey: [...key, "chart", asked?.from, asked?.to, width],
    queryFn: () => doorOf(base, password).chart(asked, width!),
    enabled: width !== null,
    placeholderData: keepPreviousData,
    retry: retryUnlessRefused,
  });
  const profile = useQuery({ queryKey: [...key, "profile"], queryFn: () => doorOf(base, password).profile(), retry: retryUnlessRefused });
  const findings = useSharedFindings({ base, password });

  // The last chart that arrived stays on screen while the next loads or when it fails.
  const [shown, setShown] = useState<ChartResponse | null>(null);
  if (chart.data && chart.data !== shown) setShown(chart.data);
  const range = rangeOf(shown?.window ?? null);
  // The door names the series' extent only as far as the share's window reaches: the limit of
  // everything this page asks for.
  const limit = rangeOf(shown?.extent ?? null);

  const [backStack, setBackStack] = useState<Range[]>([]);
  const go = (next: Range | "all") => {
    if (!limit) return;
    const target = next === "all" ? limit : clampRange(atLeastMin(next), limit);
    if (range) setBackStack((s) => [...s.slice(-(BACK_DEPTH - 1)), range]);
    setAsked(target);
  };
  const back = () => {
    const previous = backStack.at(-1);
    if (!previous) return;
    setBackStack((s) => s.slice(0, -1));
    setAsked(previous);
  };

  const s = series.data;
  const band = profile.data?.band ?? null;
  const items = findings.data?.pages.flatMap((p) => p.items) ?? [];
  const tooLarge = chart.error instanceof ApiError && chart.error.status === 422 && chart.error.message === "window_too_large";

  return (
    <section aria-label="Shared series" className="space-y-4">
      <PartError error={series.error} prefix="Could not load the series" />
      {s && (
        <dl className="flex flex-wrap gap-x-6 gap-y-1 text-sm">
          <div className="flex gap-1">
            <dt className={mutedClass}>Series</dt>
            <dd className="font-medium [overflow-wrap:anywhere]">{s.name}</dd>
          </div>
          <div className="flex gap-1">
            <dt className={mutedClass}>Unit</dt>
            <dd>{s.unit ?? "—"}</dd>
          </div>
          <div className="flex gap-1">
            <dt className={mutedClass}>Score</dt>
            <dd className="tabular-nums">
              <ScorePair series={s} />
            </dd>
          </div>
        </dl>
      )}
      <div className="grid gap-4 lg:grid-cols-[1fr_20rem]">
        <div className="min-w-0 space-y-3">
          {range && limit && <RangeBar range={range} extent={limit} onRange={go} onBack={back} canGoBack={backStack.length > 0} />}
          {tooLarge && (
            <p role="alert" className="text-sm text-amber-800 dark:text-amber-300">
              This range holds too many samples to draw. Zoom in or pick a shorter range.
            </p>
          )}
          {!tooLarge && <PartError error={chart.error} prefix="Could not load the chart" />}
          <div ref={sizer} className={`${panelClass} min-h-24`} aria-busy={chart.isFetching}>
            {shown && range && limit && s ? (
              <>
                <Suspense fallback={<p className={`text-sm ${mutedClass}`}>Loading the chart…</p>}>
                  <SeriesChart
                    chart={shown}
                    range={range}
                    label={s.name}
                    unit={s.unit}
                    overlay={{
                      rects: findingRects(items, range),
                      selected,
                      band,
                      limits: { min: s.physical_min, max: s.physical_max },
                    }}
                    onSelect={go}
                    onBack={back}
                    onKey={go}
                  />
                </Suspense>
                <ChartLegend chart={shown} band={band} series={s} marked={false} />
              </>
            ) : shown && !shown.extent ? (
              <p className="text-sm">The series has no data in what is shared.</p>
            ) : (
              !chart.error && <p className={`text-sm ${mutedClass}`}>Loading the chart…</p>
            )}
          </div>
          <SharedFindings
            findings={findings}
            withSeries={false}
            selected={selected}
            onPick={
              limit
                ? (f) => {
                    setSelected(f.id);
                    go(aroundFinding(f.window));
                  }
                : undefined
            }
          />
        </div>
        <aside className="space-y-4">
          <ProfilePanel profile={profile.data} error={profile.error} />
        </aside>
      </div>
    </section>
  );
}

/** A findings share: the list with exactly the share's filter, each finding with its series. */
function FindingsShare(door: DoorProps) {
  const findings = useSharedFindings(door);
  return <SharedFindings findings={findings} withSeries />;
}

/** An overview share: tiles, worst series, findings per day and sources, none of them a link. */
function OverviewShare({ base, password }: DoorProps) {
  const overview = useQuery({ queryKey: ["share", doorKey(base), "overview"], queryFn: () => doorOf(base, password).overview(), retry: retryUnlessRefused });
  const data = overview.data;
  return (
    <section aria-label="Shared overview" className="space-y-6">
      {overview.isPending && <p>Loading the overview…</p>}
      <PartError error={overview.error} prefix="Could not load the overview" />
      {data && data.series.total === 0 && <p>Nothing was scored in this workspace yet.</p>}
      {data && data.series.total > 0 && (
        <>
          <p className={`text-sm ${mutedClass}`}>
            {formatNumber(data.series.scored)} of {formatNumber(data.series.total)} series scored, {data.window.start} to {data.window.end} (UTC)
          </p>
          <ScoreTiles tiles={data.tiles} days={data.window.days} />
          <WorstSeries worst={data.worst} plain />
          <FindingsPerDay findings={data.findings} plain />
        </>
      )}
      {data && <SourcesStrip sources={data.sources} plain />}
    </section>
  );
}

/** A report share (spec 049): the report's window and what it covers, the issues it keeps,
 * and the chosen one (the newest unless the URL names another) drawn as on the reports
 * page, with its PDF and its CSV. The list is the door's at this moment: a new issue is in
 * it after a reload, and one the report no longer keeps is not. */
function ReportShare({ base, password, issue, onIssue }: DoorProps & IssueChoice) {
  const key = ["share", doorKey(base), "report"];
  const report = useQuery({ queryKey: key, queryFn: () => doorOf(base, password).report(), retry: retryUnlessRefused });
  const issues = report.data?.issues ?? [];
  // Only an id of the door's own list is ever asked for: the URL's word is not sent on.
  const chosen = issue === undefined ? issues[0] : issues.find((i) => i.id === issue);
  const detail = useQuery({
    queryKey: [...key, "issue", chosen?.id],
    queryFn: () => doorOf(base, password).reportIssue(chosen!.id),
    enabled: chosen !== undefined,
    retry: retryUnlessRefused,
  });
  const data = report.data;
  return (
    <section aria-label="Shared report" className="space-y-4">
      {report.isPending && <p className={`text-sm ${mutedClass}`}>Loading the report…</p>}
      <PartError error={report.error} prefix="Could not load the report" />
      {data && (
        <p className="text-sm">
          {windowWords(data.days)} (UTC) · covers: <span className="[overflow-wrap:anywhere]">{coversWords(data.asset, data.source)}</span>
        </p>
      )}
      {data && issues.length === 0 && <p>This report has no issue yet.</p>}
      {issues.length > 0 && (
        <div className="grid gap-4 lg:grid-cols-[16rem_1fr]">
          <nav aria-labelledby="shared-issues-heading" className={`${panelClass} self-start`}>
            <h2 id="shared-issues-heading" className="mb-2 text-base font-semibold">
              Issues
            </h2>
            <ul aria-label="Issues, newest first" className="max-h-80 divide-y divide-slate-200 overflow-y-auto dark:divide-slate-800">
              {issues.map((i) => (
                <li key={i.id}>
                  <button
                    type="button"
                    aria-current={i.id === chosen?.id ? "true" : undefined}
                    onClick={() => onIssue(i.id)}
                    className={`flex min-h-11 w-full flex-col gap-0.5 px-2 py-2 text-left text-sm hover:bg-slate-50 dark:hover:bg-slate-800 ${
                      i.id === chosen?.id ? "bg-sky-50 dark:bg-sky-950" : ""
                    }`}
                  >
                    <span className="font-medium tabular-nums">
                      {i.window_start} to {i.window_end}
                    </span>
                    <span className={`text-xs ${mutedClass}`}>made {formatLocalTime(i.generated_at)}</span>
                  </button>
                </li>
              ))}
            </ul>
            <p className={`mt-2 text-xs ${mutedClass}`}>A report keeps its newest 30 issues.</p>
          </nav>
          <div className="min-w-0 space-y-6">
            {chosen === undefined && (
              <p role="alert">This issue is not part of the report (any more). Choose one from the list.</p>
            )}
            {chosen !== undefined && detail.isPending && <p className={`text-sm ${mutedClass}`}>Loading the issue…</p>}
            <PartError error={detail.error} prefix="Could not load the issue" gone={ISSUE_GONE} />
            {chosen !== undefined && detail.data && (
              <>
                <h2 className="text-base font-semibold tabular-nums">
                  {detail.data.window_start} to {detail.data.window_end}
                </h2>
                {/* Keyed by the issue: a download that failed belongs to the issue it was of. */}
                <IssueView
                  key={detail.data.id}
                  windowStart={detail.data.window_start}
                  windowEnd={detail.data.window_end}
                  content={detail.data.content}
                  facts={[["Made", formatLocalTime(detail.data.generated_at)]]}
                  file={(kind) => doorOf(base, password).reportFile(detail.data.id, kind)}
                  downloadError={(error) => <PartError error={error} prefix="Could not download the file" gone={ISSUE_GONE} />}
                />
              </>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
