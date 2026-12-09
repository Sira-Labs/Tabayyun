import { Link } from "@tanstack/react-router";
import { scoreTone } from "../../components/Badges";
import { formatLocalTime, formatNumber } from "../../format";
import { metricLabel, scoreText, shownWords, type Overview } from "../../overview";
import { mutedClass } from "../suites/parts";

const cell = "px-3 py-2 align-top";

/** A score coloured like the score tiles, or a dash. */
function Score({ value }: { value: number | null }) {
  return <span className={`tabular-nums ${value === null ? mutedClass : scoreTone(value)}`}>{scoreText(value)}</span>;
}

/** "Worst series": the series ranked by their lowest value, each a link to its page; `plain`
 * names them without a link, for a reader of a share (spec 041). */
export function WorstSeries({ worst, plain = false }: { worst: Overview["worst"]; plain?: boolean }) {
  const shown = shownWords(worst.items.length, worst.n);
  return (
    <section aria-labelledby="overview-worst-heading" className="space-y-2">
      <h2 id="overview-worst-heading" className="text-base font-semibold">
        Worst series
      </h2>
      {worst.items.length === 0 ? (
        <p className={`text-sm ${mutedClass}`}>No scored series.</p>
      ) : (
        <div role="region" aria-label="Worst series, lowest value first" tabIndex={0} className="overflow-x-auto rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
          <table aria-label="Worst series, lowest value first" className="w-full text-left text-sm">
            <thead className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-600 dark:border-slate-800 dark:text-slate-400">
              <tr>
                <th scope="col" className={cell}>Series</th>
                <th scope="col" className={cell}>Asset</th>
                <th scope="col" className={cell}>Lowest</th>
                <th scope="col" className={`${cell} text-right`}>Value</th>
                <th scope="col" className={`${cell} text-right`}>Overall</th>
                <th scope="col" className={`${cell} text-right`}>Unresolved findings</th>
              </tr>
            </thead>
            <tbody>
              {worst.items.map((item) => (
                <tr key={item.series_id} className="border-b border-slate-100 last:border-0 dark:border-slate-800">
                  <td className={cell}>
                    {plain ? (
                      <span title={`Scored ${formatLocalTime(item.computed_at)}`} className="font-medium">
                        {item.name}
                      </span>
                    ) : (
                      <Link
                        to="/series/$seriesId"
                        params={{ seriesId: item.series_id }}
                        title={`Scored ${formatLocalTime(item.computed_at)}`}
                        className="font-medium underline-offset-2 hover:underline"
                      >
                        {item.name}
                      </Link>
                    )}
                  </td>
                  <td className={`${cell} break-all font-mono text-xs`}>{item.asset_path ?? <span className={mutedClass}>—</span>}</td>
                  <td className={cell}>{metricLabel(item.metric)}</td>
                  <td className={`${cell} text-right`}>
                    <Score value={item.value} />
                  </td>
                  <td className={`${cell} text-right`}>
                    <Score value={item.overall} />
                  </td>
                  <td className={`${cell} text-right tabular-nums`}>
                    {item.open_findings > 0 ? formatNumber(item.open_findings) : <span className={mutedClass}>0</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {shown && <p className={`text-sm ${mutedClass}`}>{shown}</p>}
    </section>
  );
}
