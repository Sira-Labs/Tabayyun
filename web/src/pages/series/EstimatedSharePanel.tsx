import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { estimatedShareApi, meteringGroupOf, shareText, type EstimatedShare } from "../../estimatedShare";
import { formatNumber } from "../../format";
import type { Layer } from "../../seriesChart";
import { ErrorLine, linkButtonClass, panelClass } from "../admin/ui";

const mutedClass = "text-slate-600 dark:text-slate-400";

/** Which layer the numbers come from, in words (as the chart's caption says it). */
export function layerWords(share: Pick<EstimatedShare, "layer" | "layer_version">): string {
  if (share.layer !== "corrected@latest") return "Raw layer";
  return share.layer_version
    ? `Corrected layer, version ${share.layer_version}`
    : "Corrected layer: no correction is approved yet, so this is the raw data";
}

/** The series page's "Estimated share" panel (spec 062): the monthly share of estimated
 * samples of a meter's interval series, from `GET /api/series-groups/{id}/estimated-share`.
 * Only the `interval` member of a `metering` group has one; any other series shows nothing. */
export function EstimatedSharePanel({ seriesId, layer }: { seriesId: string; layer: Layer }) {
  const [year, setYear] = useState<number | null>(null);
  const groups = useQuery({
    queryKey: ["series", seriesId, "groups"],
    queryFn: () => estimatedShareApi.groupsOf(seriesId),
    staleTime: 30_000,
  });
  const group = groups.data ? meteringGroupOf(groups.data.items, seriesId) : null;
  const share = useQuery({
    queryKey: ["series-groups", group?.id ?? null, "estimated-share", year, layer],
    queryFn: () => estimatedShareApi.share(group!.id, year, layer),
    enabled: group !== null,
  });
  // A failed groups read shows nothing, like the threshold suggestions: the panel is an aside.
  if (!group) return null;
  const data = share.data;

  return (
    <section aria-labelledby="estimated-share-heading" className={`${panelClass} space-y-2 text-sm`}>
      <h2 id="estimated-share-heading" className="text-base font-semibold">
        Estimated share
      </h2>
      <ErrorLine error={share.error} prefix="Could not load the estimated share" />
      {share.isPending && <p className={mutedClass}>Loading…</p>}
      {data && (
        <>
          <p>
            <span className="font-medium">{data.group_name}</span>, {data.year} ({data.timezone})
          </p>
          <p className={`text-xs ${mutedClass}`}>{layerWords(data)}</p>
          <div role="group" aria-label="Year" className="flex flex-wrap items-baseline gap-x-3">
            <button type="button" className={linkButtonClass} aria-label="Previous year" onClick={() => setYear(data.year - 1)}>
              ‹ {data.year - 1}
            </button>
            <span className="font-medium tabular-nums">{data.year}</span>
            <button type="button" className={linkButtonClass} aria-label="Next year" onClick={() => setYear(data.year + 1)}>
              {data.year + 1} ›
            </button>
          </div>
          {data.months.length === 0 ? (
            <p className={mutedClass}>No data of this series in {data.year}.</p>
          ) : (
            <ul
              aria-label={`Monthly estimated share of ${data.group_name}, ${data.year}`}
              className="divide-y divide-slate-200 dark:divide-slate-800"
            >
              {data.months.map((m) => (
                <li key={m.month} className="space-y-0.5 py-2">
                  <p className="flex flex-wrap items-baseline gap-x-2 tabular-nums">
                    <span data-part="month" className="font-mono text-xs">
                      {m.month}
                    </span>
                    <span data-part="share" className="text-base font-medium">
                      {shareText(m.share)}
                    </span>
                  </p>
                  <p data-part="counts" className={`text-xs ${mutedClass} tabular-nums`}>
                    {formatNumber(m.estimated)} of {formatNumber(m.intervals)} intervals estimated
                  </p>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </section>
  );
}
