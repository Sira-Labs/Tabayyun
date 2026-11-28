import { CORRECTED, type Layer } from "../../seriesChart";

const base = "min-h-9 border border-slate-300 px-3 text-sm font-medium first:rounded-l last:rounded-r last:border-l-0 dark:border-slate-700";
const on = "bg-sky-700 text-white";
const off = "bg-white hover:bg-slate-100 dark:bg-slate-900 dark:hover:bg-slate-800";

/** "Raw" and "Corrected": which layer the chart and the profile read (spec 037). */
export function LayerSwitch({ layer, onLayer }: { layer: Layer; onLayer: (layer: Layer) => void }) {
  return (
    <div role="group" aria-label="Layer" className="inline-flex">
      {(
        [
          ["raw", "Raw"],
          [CORRECTED, "Corrected"],
        ] as const
      ).map(([value, text]) => (
        <button key={value} type="button" aria-pressed={layer === value} className={`${base} ${layer === value ? on : off}`} onClick={() => onLayer(value)}>
          {text}
        </button>
      ))}
    </div>
  );
}
