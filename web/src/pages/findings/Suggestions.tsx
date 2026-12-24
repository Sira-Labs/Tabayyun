import { useInfiniteQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { suggestionKeys, suggestionsApi, type ThresholdSuggestion } from "../../suggestions";
import { ErrorLine, panelClass } from "../admin/ui";
import { SuggestionLine, useDecisions } from "../series/Suggestions";

type SeriesGroup = { seriesId: string; name: string; items: ThresholdSuggestion[] };

/** The suggestions by series, each series where its newest suggestion stands in the list. */
export function bySeries(items: ThresholdSuggestion[]): SeriesGroup[] {
  const groups = new Map<string, SeriesGroup>();
  for (const item of items) {
    const group = groups.get(item.series_id) ?? { seriesId: item.series_id, name: item.series_name ?? item.series_id, items: [] };
    group.items.push(item);
    groups.set(item.series_id, group);
  }
  return [...groups.values()];
}

/** `/findings/suggestions`: the workspace's open threshold suggestions by series (spec 086),
 * with the same "Accept" and "Dismiss" as on a series' page. */
export function WorkspaceSuggestions() {
  const canWrite = atLeast(useWorkspaceRole(), "editor");
  const decisions = useDecisions();
  const list = useInfiniteQuery({
    queryKey: suggestionKeys.workspace,
    queryFn: ({ pageParam }) => suggestionsApi.workspace(pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const groups = bySeries(list.data?.pages.flatMap((page) => page.items) ?? []);

  return (
    <section aria-labelledby="workspace-suggestions-heading" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="workspace-suggestions-heading" className="text-lg font-semibold">
          Suggestions
        </h1>
        <Link to="/findings" className="text-sm underline underline-offset-2">
          Back to the findings
        </Link>
      </div>
      <p className="text-sm">
        Checks that may be too sensitive on a series: people marked their findings as false positives or rejected their corrections. Accepting a
        suggestion adds a rule for that one series to its suite; nothing changes before that.
      </p>
      <ErrorLine error={list.error} prefix="Could not load the suggestions" />
      {/* Said here and not in the line: a suggestion somebody else decided leaves the list. */}
      {decisions.refusal && (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          {decisions.refusal.text}
        </p>
      )}
      {list.isPending && <p className="text-sm">Loading…</p>}
      {list.isSuccess && groups.length === 0 && <p className="text-sm">No open suggestions in this workspace.</p>}
      {groups.map((group) => (
        <section key={group.seriesId} aria-label={`Suggestions for ${group.name}`} className={`${panelClass} text-sm`}>
          <h2 className="text-base font-semibold">
            <Link to="/series/$seriesId" params={{ seriesId: group.seriesId }} className="underline underline-offset-2">
              {group.name}
            </Link>
          </h2>
          <ul className="mt-1 divide-y divide-slate-200 dark:divide-slate-800">
            {group.items.map((s) => (
              <SuggestionLine key={s.id} suggestion={s} canWrite={canWrite} seriesLabel={group.name} {...decisions.line} />
            ))}
          </ul>
        </section>
      ))}
      {list.hasNextPage && (
        <button
          type="button"
          onClick={() => list.fetchNextPage()}
          disabled={list.isFetchingNextPage}
          className="min-h-11 rounded border border-slate-300 px-4 py-2 text-sm font-medium disabled:opacity-50 dark:border-slate-700"
        >
          {list.isFetchingNextPage ? "Loading…" : "Load more"}
        </button>
      )}
      <p role="status" aria-live="polite" className="sr-only">
        {decisions.status}
      </p>
    </section>
  );
}
