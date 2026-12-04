import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useSearch } from "@tanstack/react-router";
import { formatNumber } from "../../format";
import { overviewApi, overviewKeys, validateOverviewSearch, type Overview as OverviewData, type OverviewSearch } from "../../overview";
import { ErrorLine } from "../admin/ui";
import { mutedClass } from "../suites/parts";
import { FindingsPerDay } from "./FindingsChart";
import { OverviewFilters } from "./Filters";
import { ShareButton } from "../share/ShareDialog";
import { SourcesStrip } from "./Sources";
import { ScoreTiles } from "./Tiles";
import { WorstSeries } from "./Worst";

/** Nothing scored yet in the workspace: where to start. */
function NothingScored() {
  return (
    <p>
      Nothing was scored in this workspace yet.{" "}
      <Link to="/runs/new" className="font-medium underline">
        New run
      </Link>
    </p>
  );
}

/** The overview's parts once the data is there. */
function OverviewBody({ data, filtered }: { data: OverviewData; filtered: boolean }) {
  // Onboarding only for a workspace without any series: one whose series were last scored
  // before the window still has findings and sources to show.
  if (data.series.total === 0 && !filtered) {
    return (
      <>
        <NothingScored />
        <SourcesStrip sources={data.sources} />
      </>
    );
  }
  return (
    <>
      <p className={`text-sm ${mutedClass}`}>
        {formatNumber(data.series.scored)} of {formatNumber(data.series.total)} series scored, {data.window.start} to {data.window.end} (UTC)
      </p>
      <ScoreTiles tiles={data.tiles} days={data.window.days} />
      <WorstSeries worst={data.worst} />
      <FindingsPerDay findings={data.findings} />
      <SourcesStrip sources={data.sources} />
    </>
  );
}

/** `/`: how the workspace's data is doing (spec 032): score tiles with their trend, the worst
 * series, new findings per day and the sources' health, filtered through the URL. */
export function Overview() {
  // The router merges the root's raw search into this route's: keep the known keys only.
  const search = validateOverviewSearch(useSearch({ from: "/_app/" }) as Record<string, unknown>);
  const navigate = useNavigate({ from: "/" });
  const overview = useQuery({
    queryKey: overviewKeys.get(search),
    queryFn: () => overviewApi.get(search),
    placeholderData: keepPreviousData,
  });
  const change = (part: OverviewSearch) =>
    void navigate({ search: (prev: OverviewSearch) => validateOverviewSearch({ ...prev, ...part }), replace: true });
  const filtered = search.asset !== undefined || search.source !== undefined;

  return (
    <section aria-labelledby="overview-heading" className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="overview-heading" className="text-lg font-semibold">
          Overview
        </h1>
        <ShareButton target={{ type: "overview", search }} />
      </div>
      <OverviewFilters search={search} onChange={change} />
      {overview.isPending && <p>Loading the overview…</p>}
      <ErrorLine error={overview.error} prefix="Could not load the overview" />
      {/* While a changed filter loads, the numbers on screen are those of the filter before:
          they are marked as such and dimmed until the new ones arrive. */}
      {overview.isPlaceholderData && (
        <p role="status" className={`text-sm ${mutedClass}`}>
          Updating for the changed filter…
        </p>
      )}
      {overview.data && (
        <div aria-busy={overview.isPlaceholderData} className={`space-y-6 ${overview.isPlaceholderData ? "opacity-50" : ""}`}>
          <OverviewBody data={overview.data} filtered={filtered} />
        </div>
      )}
    </section>
  );
}
