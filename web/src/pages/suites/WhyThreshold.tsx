import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { apiGet } from "../../api";
import { assetTypesApi, sourceLabel, type SeriesCheck, type SeriesThreshold } from "../../assetTypes";
import { valueText } from "../../suiteParams";
import type { Dataset, Suite } from "../../suites";
import { ErrorLine, panelClass, selectClass } from "../admin/ui";
import { mutedClass } from "./parts";

const BADGE: Record<SeriesThreshold["source"], string> = {
  rule: "bg-fuchsia-100 text-fuchsia-900 dark:bg-fuchsia-950 dark:text-fuchsia-200",
  override: "bg-sky-100 text-sky-900 dark:bg-sky-950 dark:text-sky-200",
  template: "bg-teal-100 text-teal-900 dark:bg-teal-950 dark:text-teal-200",
  metadata: "bg-emerald-100 text-emerald-900 dark:bg-emerald-950 dark:text-emerald-200",
  baseline: "bg-amber-100 text-amber-900 dark:bg-amber-950 dark:text-amber-200",
  default: "bg-slate-100 text-slate-800 dark:bg-slate-800 dark:text-slate-200",
};

/** "Why this threshold" for one series (spec 089): pick a series of the suite's dataset, and
 * every enabled check lists its parameters with the value that applies there and where it
 * comes from: a rule of the suite, the suite, the series' asset type, metadata, baseline or
 * default. Nothing is loaded until the panel is opened. */
export function WhyThreshold({ suite }: { suite: Suite }) {
  const [open, setOpen] = useState(false);
  const [seriesId, setSeriesId] = useState("");
  const dataset = useQuery({
    queryKey: ["datasets", suite.dataset_id],
    queryFn: () => apiGet<Dataset>(`/api/datasets/${encodeURIComponent(suite.dataset_id ?? "")}`),
    enabled: open && suite.dataset_id !== null,
  });
  const why = useQuery({
    // The suite's change is part of the key: an edit of the suite asks again.
    queryKey: ["suites", suite.id, "why", seriesId, suite.updated_at],
    queryFn: () => assetTypesApi.why(suite.id, seriesId),
    enabled: seriesId !== "",
  });
  return (
    <section aria-labelledby="suite-why-heading" className={`${panelClass} space-y-3`}>
      <h2 id="suite-why-heading" className="font-semibold">
        Why this threshold, for a series
      </h2>
      {suite.dataset_id === null ? (
        <p className={`text-sm ${mutedClass}`}>The suite has no dataset, so it has no series to ask about.</p>
      ) : !open ? (
        <button type="button" className="text-sm underline underline-offset-2" onClick={() => setOpen(true)}>
          Choose a series of the dataset
        </button>
      ) : (
        <>
          {dataset.isPending && <p>Loading the dataset's series…</p>}
          <ErrorLine error={dataset.error} prefix="Could not load the dataset" />
          {dataset.data && (
            <label className="flex flex-col gap-1 text-sm sm:max-w-sm">
              Series
              <select className={selectClass} value={seriesId} onChange={(e) => setSeriesId(e.target.value)}>
                <option value="">Choose a series…</option>
                {dataset.data.series.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.external_id}
                  </option>
                ))}
              </select>
            </label>
          )}
          {seriesId !== "" && why.isPending && <p>Resolving…</p>}
          <ErrorLine error={why.error} prefix="Could not resolve the thresholds" />
          {why.data && (
            <div className="space-y-3" aria-live="polite">
              <p className="text-sm">
                {why.data.series.name}:{" "}
                {why.data.series.asset_type ? `asset type ${why.data.series.asset_type.name}` : "no asset type"}
              </p>
              {why.data.checks.map((check) => (
                <CheckOnSeries key={check.id} check={check} series={why.data.series.name} />
              ))}
            </div>
          )}
        </>
      )}
    </section>
  );
}

function CheckOnSeries({ check, series }: { check: SeriesCheck; series: string }) {
  if (!check.runs) {
    return (
      <p className="text-sm">
        <span className="font-mono">{check.id}</span>: not run on this series (rule {(check.rule ?? 0) + 1})
      </p>
    );
  }
  const name = `Thresholds of ${check.id} on ${series}`;
  return (
    <div className="space-y-1">
      <h3 className="font-mono text-sm font-medium">{check.id}</h3>
      {check.thresholds.length === 0 ? (
        <p className={`text-sm ${mutedClass}`}>No parameters.</p>
      ) : (
        <div role="region" aria-label={name} tabIndex={0} className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <caption className="sr-only">{name}</caption>
            <thead className={`text-xs uppercase tracking-wide ${mutedClass}`}>
              <tr>
                <th scope="col" className="w-1/4 p-1">Parameter</th>
                <th scope="col" className="w-1/4 p-1">Value</th>
                <th scope="col" className="p-1">Source</th>
              </tr>
            </thead>
            <tbody>
              {check.thresholds.map((t) => (
                <tr key={t.param} className="border-t border-slate-200 dark:border-slate-800">
                  <td className="p-1 font-mono text-xs">{t.param}</td>
                  <td className="p-1 font-mono text-xs tabular-nums">{t.value === null || t.value === undefined ? "—" : valueText(t.value)}</td>
                  <td className="p-1">
                    <span title={t.note ?? undefined} className={`rounded px-2 py-0.5 text-xs font-medium ${BADGE[t.source] ?? ""}`}>
                      {sourceLabel(t)}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
