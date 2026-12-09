import { Suspense, lazy, useState } from "react";
import { countsSentence, type CorrectionRange, type PreviewResponse } from "../../corrections";
import { formatLocalTime, formatNumber } from "../../format";
import { linkButtonClass } from "../admin/ui";

// uPlot is already on the page with the series chart; the preview's chart loads when first shown.
const PreviewChart = lazy(() => import("../../components/chart/PreviewChart"));

const mutedClass = "text-slate-600 dark:text-slate-400";

/** The ranges a correction touches (or touched), with what happened in each. */
export function RangesTable({ ranges, caption }: { ranges: CorrectionRange[]; caption: string }) {
  if (ranges.length === 0) return <p className={`text-sm ${mutedClass}`}>No sample is touched.</p>;
  return (
    <div role="region" aria-label={caption} tabIndex={0} className="max-h-72 overflow-auto rounded border border-slate-200 dark:border-slate-800">
      <table className="w-full text-left text-xs">
        <caption className="sr-only">{caption}</caption>
        <thead className="sticky top-0 bg-slate-100 dark:bg-slate-800">
          <tr>
            <th scope="col" className="p-2">From</th>
            <th scope="col" className="p-2">To</th>
            <th scope="col" className="p-2 text-right">Added</th>
            <th scope="col" className="p-2 text-right">Changed</th>
            <th scope="col" className="p-2 text-right">Removed</th>
          </tr>
        </thead>
        <tbody>
          {ranges.map((r) => (
            <tr key={`${r.from}-${r.to}`} className="border-t border-slate-200 dark:border-slate-800">
              <td className="p-2">{formatLocalTime(Number(r.from))}</td>
              <td className="p-2">{formatLocalTime(Number(r.to))}</td>
              <td className="p-2 text-right tabular-nums">{formatNumber(r.added)}</td>
              <td className="p-2 text-right tabular-nums">{formatNumber(r.changed)}</td>
              <td className="p-2 text-right tabular-nums">{formatNumber(r.removed)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** What a correction would do: the sentence of counts, the curve before and after around
 * the window, and the touched ranges as a table (spec 037). */
export function CorrectionPreview({ preview, label, unit }: { preview: PreviewResponse; label: string; unit: string | null }) {
  const [tableOpen, setTableOpen] = useState(false);
  const base = preview.base_version === null ? "the raw layer" : `the corrected layer, version ${preview.base_version}`;
  return (
    <div className="space-y-2" data-testid="correction-preview">
      <p role="status" className="text-sm font-medium">
        {countsSentence(preview.stats)}
      </p>
      <p className={`text-xs ${mutedClass}`}>
        Computed on {base}; {formatNumber(preview.stats.rows)} {preview.stats.rows === 1 ? "sample" : "samples"} in the window afterwards. Nothing
        is stored until you propose.
      </p>
      <Suspense fallback={<p className={`text-sm ${mutedClass}`}>Loading the chart…</p>}>
        <PreviewChart preview={preview} label={label} unit={unit} />
      </Suspense>
      <div className={`flex flex-wrap gap-x-4 gap-y-1 text-xs ${mutedClass}`}>
        <span>
          <span aria-hidden className="mr-1 inline-block w-4 border-t-2 border-slate-500 align-middle" />
          Before
        </span>
        <span>
          <span aria-hidden className="mr-1 inline-block w-4 border-t-2 border-sky-600 align-middle" />
          After
        </span>
        <span>
          <span aria-hidden className="mr-1 inline-block h-2 w-3 border border-dashed border-violet-500 bg-violet-500/20 align-middle" />
          Window, {formatLocalTime(Number(preview.window.from))} to {formatLocalTime(Number(preview.window.to))}
        </span>
      </div>
      <button type="button" className={linkButtonClass} aria-expanded={tableOpen} onClick={() => setTableOpen((v) => !v)}>
        View as table
      </button>
      {tableOpen && <RangesTable ranges={preview.ranges} caption="Ranges this correction would touch" />}
    </div>
  );
}
