import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearch } from "@tanstack/react-router";
import { Suspense, lazy, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { ApiError, api } from "../api";
import { compareSearchOfFinding } from "../compare/findings";
import { MAX_SERIES, searchOfState } from "../compare/url";
import { FindingMode, SeverityBadge } from "../components/Badges";
import { emptyForm, formOfCorrection, rescorePolling, scoreIncludes, windowOf, withWindow, type Awaited, type Correction, type CorrectionForm } from "../corrections";
import { atLeast, useWorkspaceRole } from "../hooks/useWorkspaceRole";
import { buttonClass } from "../components/Brand";
import { RUG_CLASS } from "../components/chart/rug";
import { formatDuration, formatLocalTime, formatNumber } from "../format";
import { modesOf } from "../operatingModes";
import {
  CORRECTED,
  PRESETS,
  aroundFinding,
  atLeastMin,
  chartApi,
  findingRects,
  layerOfSearch,
  presetRange,
  rangeOfSearch,
  requestWidth,
  searchOfLayer,
  searchOfRange,
  validateSeriesPageSearch,
  type Band,
  type ChartResponse,
  type Layer,
  type ProfileResponse,
  type Range,
} from "../seriesChart";
import { sourcesApi } from "../sources";
import { formatStep } from "../timeline";
import type { Finding, Series } from "../types";
import { ErrorLine, inputClass, linkButtonClass, panelClass } from "./admin/ui";
import { SeriesPicker } from "./compare/SeriesPicker";
import { ShareButton } from "./share/ShareDialog";
import { AssetTypeField } from "./series/AssetTypeField";
import { BaselinePanel } from "./series/BaselinePanel";
import { Corrections, useCorrections } from "./series/Corrections";
import { EstimatedSharePanel } from "./series/EstimatedSharePanel";
import { LayerSwitch } from "./series/LayerSwitch";
import { ModesPanel, OperatingModesField } from "./series/OperatingModes";
import { Suggestions } from "./series/Suggestions";

// uPlot loads with the series page, not with the app; the page starts the download as it
// mounts, alongside its API requests, instead of after the chart data arrives.
const loadChart = () => import("../components/chart/SeriesChart");
const SeriesChart = lazy(loadChart);

const NS_PER_MS = 1e6;
// How many ranges "Back" remembers.
const BACK_DEPTH = 50;

/** A datetime-local value (local time, minutes) of an ns instant. */
export function localInput(ns: number): string {
  const d = new Date(ns / NS_PER_MS);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** The ns instant of a datetime-local value, or NaN. */
export function nsOfInput(value: string): number {
  return Date.parse(value) * NS_PER_MS;
}

/** A window of ns strings as a range. */
export function rangeOf(window: { from: string; to: string } | { start: string; end: string } | null): Range | null {
  if (!window) return null;
  const [from, to] = "from" in window ? [window.from, window.to] : [window.start, window.end];
  return { from: Number(from), to: Number(to) };
}

/** The request width, measured from the element; null until the first measurement. */
export function useRequestWidth() {
  const ref = useRef<HTMLDivElement>(null);
  // Without ResizeObserver (tests, old browsers) the chart asks for 1200 px.
  const [width, setWidth] = useState<number | null>(typeof ResizeObserver === "undefined" ? 1200 : null);
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => setWidth(requestWidth(el.clientWidth)));
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  return { ref, width };
}

/** What the page keeps about the correction being written (spec 037); it starts afresh with another series. */
type Draft = {
  seriesId: string;
  form: CorrectionForm;
  open: boolean;
  /** Whether a drag on the chart marks the window instead of zooming. */
  selecting: boolean;
  /** Counts up when the form is filled from a finding or a correction, so it takes the focus. */
  focusKey: number;
  /** The approved version whose score the page is waiting for, and since when. */
  rescore: Awaited | null;
};

const newDraft = (seriesId: string): Draft => ({ seriesId, form: emptyForm(), open: false, selecting: false, focusKey: 0, rescore: null });

/** `/series/$seriesId`: values with findings, quality, band and limits; profile and metadata
 * (spec 025); the layer switch, the score pair and the corrections (spec 037). */
export function SeriesDetail() {
  const { seriesId } = useParams({ from: "/_app/series/$seriesId" });
  // The router merges the root's raw search into this route's: keep the known keys only.
  const search = validateSeriesPageSearch(useSearch({ from: "/_app/series/$seriesId" }) as Record<string, unknown>);
  const navigate = useNavigate({ from: "/series/$seriesId" });
  const urlRange = rangeOfSearch(search);
  const layer = layerOfSearch(search);
  const canWrite = atLeast(useWorkspaceRole(), "editor");
  const { ref: sizer, width } = useRequestWidth();
  const [stored, setDraft] = useState<Draft>(() => newDraft(seriesId));
  const draft = stored.seriesId === seriesId ? stored : newDraft(seriesId);
  if (draft !== stored) setDraft(draft);
  const patchDraft = (patch: Partial<Draft>) => setDraft((d) => ({ ...d, ...patch }));
  useEffect(() => {
    void loadChart();
  }, []);

  const series = useQuery({
    queryKey: ["series", seriesId],
    queryFn: () => api.getSeries(seriesId),
    // After an approval the corrected layer is scored by a job: look for its score for a while.
    refetchInterval: (q) => {
      const waiting = draft.rescore;
      if (!waiting || scoreIncludes(q.state.data?.corrected_score, waiting)) return false;
      return Date.now() - waiting.since < rescorePolling.timeoutMs ? rescorePolling.intervalMs : false;
    },
  });
  const corrections = useCorrections(seriesId);
  const sourceId = series.data?.source_id;
  const source = useQuery({
    queryKey: ["sources", sourceId],
    queryFn: () => sourcesApi.get(sourceId!),
    enabled: !!sourceId,
  });
  const chart = useQuery({
    queryKey: ["series", seriesId, "chart", urlRange?.from, urlRange?.to, width, layer],
    queryFn: () => chartApi.chart(seriesId, urlRange, width!, layer),
    enabled: width !== null,
    placeholderData: keepPreviousData,
  });
  const profile = useQuery({
    queryKey: ["series", seriesId, "profile", layer],
    queryFn: () => chartApi.profile(seriesId, layer),
    placeholderData: keepPreviousData,
  });

  // The last chart that arrived stays on screen while the next loads or when it fails.
  const [shown, setShown] = useState<ChartResponse | null>(null);
  if (chart.data && chart.data !== shown) setShown(chart.data);
  // Which series the chart on screen was loaded for: after a change of series the previous
  // chart stays until the new one arrives, and its window must not go into a share.
  const [shownFor, setShownFor] = useState<string | null>(null);
  if (chart.data && !chart.isPlaceholderData && shownFor !== seriesId) setShownFor(seriesId);
  const range = rangeOf(shown?.window ?? null);
  const extent = rangeOf(shown?.extent ?? null);

  const findings = useQuery({
    queryKey: ["series", seriesId, "findings", range?.from, range?.to],
    queryFn: () => chartApi.findings(seriesId, range!),
    enabled: range !== null,
    placeholderData: keepPreviousData,
  });

  const [backStack, setBackStack] = useState<Range[]>([]);
  const go = (next: Range | "all", finding?: string) => {
    const target = next === "all" ? extent : atLeastMin(next);
    if (!target) return;
    if (range) setBackStack((s) => [...s.slice(-(BACK_DEPTH - 1)), range]);
    void navigate({ search: { ...searchOfRange(target), ...(finding ? { finding } : {}), ...searchOfLayer(layer) } });
  };
  const back = () => {
    const previous = backStack.at(-1);
    if (!previous) return;
    setBackStack((s) => s.slice(0, -1));
    void navigate({ search: { ...searchOfRange(previous), ...searchOfLayer(layer) } });
  };
  // The layer is part of the URL and stays across zoom and pan; the range and finding stay too.
  const setLayer = (next: Layer) =>
    void navigate({
      search: { ...(urlRange ? searchOfRange(urlRange) : {}), ...(search.finding ? { finding: search.finding } : {}), ...searchOfLayer(next) },
    });

  const tooLarge = chart.error instanceof ApiError && chart.error.status === 422 && chart.error.message === "window_too_large";
  const items = findings.data?.items ?? [];
  const selected = items.some((f) => f.id === search.finding) ? search.finding : undefined;

  useEffect(() => {
    if (selected) document.getElementById(`finding-${selected}`)?.scrollIntoView?.({ block: "nearest" });
  }, [selected]);

  if (series.error instanceof ApiError && series.error.status === 404) return <p className="p-6">Series not found.</p>;
  const s = series.data;
  const band = profile.data?.band ?? null;
  // The switch is there once there is a corrected layer to read (or the URL already names it).
  const hasCorrected =
    !!s?.corrected_score || layer === CORRECTED || (corrections.data?.items.some((c) => c.status === "approved") ?? false);
  const marked = canWrite && draft.open ? windowOf(draft.form) : null;
  const selecting = canWrite && draft.open && draft.selecting;
  const mark = (window: Range) => patchDraft({ form: withWindow(draft.form, window) });
  const correctFinding = (f: Finding) =>
    patchDraft({
      form: { ...withWindow(draft.form, { from: f.window.start, to: f.window.end }), findingId: f.id },
      open: true,
      focusKey: draft.focusKey + 1,
    });
  const proposeAgain = (c: Correction) => patchDraft({ form: formOfCorrection(c), open: true, focusKey: draft.focusKey + 1 });
  const draftFinding = draft.form.findingId ? items.find((f) => f.id === draft.form.findingId) : undefined;

  return (
    <section aria-labelledby="series-heading" className="space-y-4">
      <SeriesHeader
        series={s}
        sourceName={source.data?.name}
        actions={
          // Admins share what is on screen (spec 041): the chart's own layer and window.
          s && (
            <ShareButton
              target={{
                type: "series",
                seriesId,
                name: s.name,
                layer: layerOfSearch({ layer: shown?.layer ?? layer }) === CORRECTED ? "corrected" : "raw",
                onScreen: shownFor === seriesId ? range : null,
              }}
            />
          )
        }
      />
      <CompareWith seriesId={seriesId} range={urlRange} />
      <ErrorLine error={series.error} prefix="Could not load the series" />
      <div className="grid gap-4 lg:grid-cols-[1fr_20rem]">
        <div className="min-w-0 space-y-3">
          {range && extent && <RangeBar range={range} extent={extent} onRange={go} onBack={back} canGoBack={backStack.length > 0} />}
          {tooLarge && (
            <p role="alert" className="text-sm text-amber-800 dark:text-amber-300">
              This range holds too many samples to draw. Zoom in or pick a shorter range.
            </p>
          )}
          {!tooLarge && <ErrorLine error={chart.error} prefix="Could not load the chart" />}
          {hasCorrected && <LayerSwitch layer={layer} onLayer={setLayer} />}
          <div ref={sizer} className={`${panelClass} min-h-24`} aria-busy={chart.isFetching}>
            {shown && range && extent && s ? (
              <>
                <Suspense fallback={<p className="text-sm text-slate-600 dark:text-slate-400">Loading the chart…</p>}>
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
                      mark: marked,
                    }}
                    onSelect={(r) => (selecting ? mark(r) : go(r))}
                    onBack={back}
                    onKey={(next) => go(next)}
                    dragMarks={selecting}
                  />
                </Suspense>
                <ChartLegend chart={shown} band={band} series={s} marked={marked !== null} />
              </>
            ) : shown && !shown.extent ? (
              <EmptyState sourceId={sourceId} sourceType={source.data?.type} />
            ) : (
              <p className="text-sm text-slate-600 dark:text-slate-400">Loading the chart…</p>
            )}
          </div>
          {s && (
            <Corrections
              seriesId={seriesId}
              label={s.name}
              unit={s.unit}
              canWrite={canWrite}
              form={draft.form}
              onForm={(form) => patchDraft({ form })}
              formOpen={draft.open}
              onFormOpen={(open) => patchDraft(open ? { open } : { open, selecting: false })}
              selecting={draft.selecting}
              onSelecting={(on) => patchDraft({ selecting: on })}
              visible={range}
              // The chart on screen may be of another layer than the URL asks for (the next
              // one is loading, or failed): a download is of what is seen.
              layer={layerOfSearch({ layer: shown?.layer })}
              hasCorrectedScore={!!s.corrected_score}
              width={width}
              findingSummary={draftFinding?.summary ?? null}
              focusKey={draft.focusKey}
              onProposeAgain={proposeAgain}
              onApproved={(c) => patchDraft({ rescore: { version: c.version, decidedAt: c.decided_at, since: Date.now() } })}
              onProposed={() => patchDraft({ form: emptyForm(), selecting: false })}
            />
          )}
          <Suggestions key={seriesId} seriesId={seriesId} canWrite={canWrite} />
          {range && (
            <FindingsList
              findings={items}
              selected={selected}
              loading={findings.isPending}
              onPick={(f) => go(aroundFinding(f.window), f.id)}
              onCorrect={canWrite ? correctFinding : undefined}
            />
          )}
        </div>
        <aside className="space-y-4">
          {s && <MetadataPanel series={s} canWrite={canWrite} />}
          {/* The modes of the range on screen, for a series that defines some (spec 090). */}
          {s && modesOf(s.metadata) && <ModesPanel seriesId={seriesId} range={shownFor === seriesId ? range : null} />}
          <ProfilePanel profile={profile.data} error={profile.error} />
          {/* Each panel starts afresh with another series. Siblings need keys of their own:
              with one key for both, React loses track of one when a panel above them appears. */}
          <BaselinePanel key={`baseline ${seriesId}`} seriesId={seriesId} />
          <EstimatedSharePanel key={`share ${seriesId}`} seriesId={seriesId} layer={layer} />
        </aside>
      </div>
    </section>
  );
}

/** "Compare with…": pick up to seven more series and open them next to this one (spec 018). */
function CompareWith({ seriesId, range }: { seriesId: string; range: Range | null }) {
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  return (
    <div className="space-y-2">
      <button type="button" className={linkButtonClass} aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        Compare with…
      </button>
      {open && (
        <div className={panelClass}>
          <SeriesPicker
            initial={[]}
            exclude={[seriesId]}
            min={1}
            max={MAX_SERIES - 1}
            submitLabel="Compare"
            onSubmit={(ids) =>
              void navigate({ to: "/compare", search: searchOfState({ series: [seriesId, ...ids], range, layout: "auto", norm: "raw" }) })
            }
          />
        </div>
      )}
    </div>
  );
}

function SeriesHeader({ series, sourceName, actions }: { series: Series | undefined; sourceName: string | undefined; actions?: ReactNode }) {
  return (
    <header className="space-y-1">
      <p className="text-sm">
        <Link to="/series" className="text-sky-800 underline underline-offset-2 dark:text-sky-300">
          Series
        </Link>
      </p>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="series-heading" className="min-w-0 text-lg font-semibold [overflow-wrap:anywhere]">
          {series?.name ?? "Series"}
        </h1>
        {actions}
      </div>
      {series && (
        <dl className="flex flex-wrap gap-x-6 gap-y-1 text-sm">
          <div className="flex gap-1">
            <dt className="text-slate-600 dark:text-slate-400">External id</dt>
            <dd className="break-all font-mono text-xs leading-5">{series.external_id}</dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-slate-600 dark:text-slate-400">Source</dt>
            <dd>
              <Link
                to="/sources/$sourceId"
                params={{ sourceId: series.source_id }}
                className="text-sky-800 underline underline-offset-2 dark:text-sky-300"
              >
                {sourceName ?? "open"}
              </Link>
            </dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-slate-600 dark:text-slate-400">Unit</dt>
            <dd>{series.unit ?? "—"}</dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-slate-600 dark:text-slate-400">Kind</dt>
            <dd>{series.kind}</dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-slate-600 dark:text-slate-400">Score</dt>
            <dd className="tabular-nums">
              <ScorePair series={series} />
            </dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-slate-600 dark:text-slate-400">Open findings</dt>
            <dd className="tabular-nums">{series.open_findings}</dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-slate-600 dark:text-slate-400">Last run</dt>
            <dd>{series.last_run_at ? formatLocalTime(series.last_run_at) : "—"}</dd>
          </div>
        </dl>
      )}
    </header>
  );
}

/** The score: "61.0", or "61.0 → 94.0 corrected" once the corrected layer is scored. Both
 * numbers of the pair come from the same scoring, so they compare. */
export function ScorePair({ series }: { series: Pick<Series, "latest_score" | "corrected_score"> }) {
  const corrected = series.corrected_score;
  if (!corrected) return <>{series.latest_score ? series.latest_score.overall.toFixed(1) : "—"}</>;
  return (
    <span title={`Raw and corrected layer scored with the same checks, version ${corrected.version}`}>
      {corrected.raw.overall.toFixed(1)} <span aria-hidden>→</span>
      <span className="sr-only">to</span> {corrected.overall.toFixed(1)} corrected
    </span>
  );
}

export type RangeBarProps = {
  range: Range;
  extent: Range;
  onRange: (next: Range | "all") => void;
  onBack: () => void;
  canGoBack: boolean;
};

/** Presets, From and To inputs, and Back. */
export function RangeBar({ range, extent, onRange, onBack, canGoBack }: RangeBarProps) {
  const [fromText, setFromText] = useState(localInput(range.from));
  const [toText, setToText] = useState(localInput(range.to));
  const [error, setError] = useState<string | null>(null);
  // Follow range changes made elsewhere (zoom, keys, back), keyed on the range shown.
  const [shownKey, setShownKey] = useState(`${range.from}-${range.to}`);
  const key = `${range.from}-${range.to}`;
  if (key !== shownKey) {
    setShownKey(key);
    setFromText(localInput(range.from));
    setToText(localInput(range.to));
    setError(null);
  }
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const from = nsOfInput(fromText);
    const to = nsOfInput(toText);
    if (!Number.isFinite(from) || !Number.isFinite(to)) return setError("Enter both From and To.");
    if (to <= from) return setError("To must be later than From.");
    setError(null);
    onRange({ from, to });
  };
  const chip = "rounded border border-slate-300 px-2 py-1 text-sm hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-800";
  return (
    <form onSubmit={submit} aria-label="Range" className="flex flex-wrap items-end gap-2">
      <div role="group" aria-label="Presets" className="flex flex-wrap gap-1">
        {PRESETS.map((p) => (
          <button key={p.key} type="button" className={chip} onClick={() => onRange(presetRange(extent, p.span))}>
            {p.label}
          </button>
        ))}
        <button type="button" className={chip} onClick={() => onRange("all")}>
          All
        </button>
      </div>
      <label className="flex flex-col gap-1 text-sm">
        From
        <input type="datetime-local" className={inputClass} value={fromText} onChange={(e) => setFromText(e.target.value)} />
      </label>
      <label className="flex flex-col gap-1 text-sm">
        To
        <input type="datetime-local" className={inputClass} value={toText} onChange={(e) => setToText(e.target.value)} />
      </label>
      <button type="submit" className={buttonClass}>
        Show
      </button>
      <button type="button" className={chip} onClick={onBack} disabled={!canGoBack}>
        Back
      </button>
      {error && (
        <p role="alert" className="basis-full text-sm text-red-700 dark:text-red-400">
          {error}
        </p>
      )}
    </form>
  );
}

/** Which layer the chart shows, in words. */
function layerWords(chart: ChartResponse): string {
  // The answer's own layer: a chart kept while another layer loads (or fails) keeps its name.
  if (chart.layer !== CORRECTED) return "Raw layer";
  return chart.layer_version ? `Corrected layer, version ${chart.layer_version}` : "Corrected layer: no correction is approved yet, so this is the raw data";
}

type LegendProps = { chart: ChartResponse; band: Band | null; series: Pick<Series, "physical_min" | "physical_max">; marked: boolean };

export function ChartLegend({ chart, band, series, marked }: LegendProps) {
  const limits = series.physical_min !== null || series.physical_max !== null;
  return (
    <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-600 dark:text-slate-400">
      <span data-testid="chart-layer" className="font-medium text-slate-900 dark:text-slate-100">
        {layerWords(chart)}
      </span>
      <span>
        {formatNumber(chart.n_raw)} samples, {formatNumber(chart.ts.length)} drawn
      </span>
      {band && (
        <span>
          <span aria-hidden className="mr-1 inline-block h-2 w-3 bg-sky-500/30 align-middle" />
          Operating band {formatNumber(band.lo)} to {formatNumber(band.hi)} (
          {band.source === "metadata" ? "from the series' operational range" : "learned from the last 28 days"})
        </span>
      )}
      {limits && (
        <span>
          <span aria-hidden className="mr-1 inline-block w-3 border-t-2 border-dashed border-red-600 align-middle" />
          Physical limits
        </span>
      )}
      {marked && (
        <span>
          <span aria-hidden className="mr-1 inline-block h-2 w-3 border border-dashed border-violet-500 bg-violet-500/20 align-middle" />
          Window to correct
        </span>
      )}
      <span>
        Quality:{" "}
        {(["bad", "estimated", "uncertain"] as const).map((q) => (
          <span key={q} className="mr-2">
            <span aria-hidden className={`mr-1 inline-block h-2 w-3 align-middle ${RUG_CLASS[q]}`} />
            {q}
          </span>
        ))}
      </span>
    </div>
  );
}

function EmptyState({ sourceId, sourceType }: { sourceId: string | undefined; sourceType: string | undefined }) {
  return (
    <div className="space-y-1 text-sm">
      <p>No data is cached for this series yet.</p>
      {sourceId && sourceType && sourceType !== "upload" && (
        <p>
          Fetch a window on{" "}
          <Link to="/sources/$sourceId" params={{ sourceId }} className="text-sky-800 underline underline-offset-2 dark:text-sky-300">
            its source's page
          </Link>{" "}
          to see it here.
        </p>
      )}
    </div>
  );
}

type FindingsListProps = {
  findings: Finding[];
  selected: string | undefined;
  loading: boolean;
  onPick: (finding: Finding) => void;
  /** Editors: start a correction of the selected finding's window. */
  onCorrect?: (finding: Finding) => void;
};

function FindingsList({ findings, selected, loading, onPick, onCorrect }: FindingsListProps) {
  return (
    <section aria-labelledby="window-findings" className={panelClass}>
      <h2 id="window-findings" className="mb-2 text-base font-semibold">
        Findings in this range
      </h2>
      {loading ? (
        <p className="text-sm text-slate-600 dark:text-slate-400">Loading…</p>
      ) : findings.length === 0 ? (
        <p className="text-sm text-slate-600 dark:text-slate-400">No findings in this range.</p>
      ) : (
        <ul className="divide-y divide-slate-200 dark:divide-slate-800">
          {findings.map((f) => (
            <li key={f.id} id={`finding-${f.id}`}>
              <button
                type="button"
                aria-current={f.id === selected ? "true" : undefined}
                onClick={() => onPick(f)}
                className={`flex w-full flex-col gap-1 px-2 py-2 text-left text-sm hover:bg-slate-50 dark:hover:bg-slate-800 ${
                  f.id === selected ? "bg-sky-50 dark:bg-sky-950" : ""
                }`}
              >
                <span className="flex flex-wrap items-center gap-2">
                  <SeverityBadge severity={f.severity} />
                  <span className="font-mono text-xs">{f.check_id}</span>
                  <span className="text-xs text-slate-600 dark:text-slate-400">
                    {formatLocalTime(f.window.start)} · {formatDuration(f.window.end - f.window.start)}
                    {f.status !== "open" ? ` · ${f.status}` : ""}
                  </span>
                  <FindingMode finding={f} />
                </span>
                <span>{f.summary}</span>
              </button>
              {onCorrect && f.id === selected && (
                <button type="button" className={`${linkButtonClass} mb-2 ml-2`} onClick={() => onCorrect(f)}>
                  Correct this window
                </button>
              )}
              <CompareLink finding={f} />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/** A link to the compare view of a finding that involves several series, or nothing. */
function CompareLink({ finding }: { finding: Finding }) {
  const search = compareSearchOfFinding(finding);
  if (!search) return null;
  return (
    <Link to="/compare" search={search} className="mb-2 ml-2 inline-block text-sm text-sky-800 underline underline-offset-2 dark:text-sky-300">
      Compare the series involved
    </Link>
  );
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <>
      <dt className="text-slate-600 dark:text-slate-400">{label}</dt>
      <dd>{children}</dd>
    </>
  );
}

const num = (v: number | null | undefined) => (v === null || v === undefined ? "—" : formatNumber(v));

function MetadataPanel({ series: s, canWrite }: { series: Series; canWrite: boolean }) {
  const range = (lo: number | null, hi: number | null) => (lo === null && hi === null ? "not set" : `${num(lo)} to ${num(hi)}`);
  const extra = Object.entries(s.metadata ?? {}).filter(([, v]) => v === null || ["string", "number", "boolean"].includes(typeof v));
  return (
    <section aria-labelledby="metadata-heading" className={`${panelClass} text-sm`}>
      <h2 id="metadata-heading" className="mb-2 text-base font-semibold">
        Metadata
      </h2>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
        <Row label="Sampling">{s.expected_interval_ns ? formatStep(s.expected_interval_ns) : "not set"}</Row>
        <Row label="Physical limits">{range(s.physical_min, s.physical_max)}</Row>
        <Row label="Operational range">{range(s.operational_min, s.operational_max)}</Row>
        <Row label="Resolution">{num(s.resolution)}</Row>
        <Row label="Never negative">{s.non_negative === null || s.non_negative === undefined ? "not set" : s.non_negative ? "yes" : "no"}</Row>
        <Row label="Asset path">{s.asset_path ?? "—"}</Row>
        <Row label="Asset type">
          <AssetTypeField series={s} canWrite={canWrite} />
        </Row>
        <Row label="Operating modes">
          <OperatingModesField key={s.id} series={s} canWrite={canWrite} />
        </Row>
        {extra.map(([k, v]) => (
          <Row key={k} label={k}>
            {String(v)}
          </Row>
        ))}
      </dl>
    </section>
  );
}

export function ProfilePanel({ profile, error }: { profile: ProfileResponse | undefined; error: unknown }) {
  const p = profile?.profile;
  const counts = profile?.quality_counts;
  const total = counts ? Object.values(counts).reduce((a, b) => a + b, 0) : 0;
  const window = rangeOf(profile?.window ?? null);
  return (
    <section aria-labelledby="profile-heading" className={`${panelClass} text-sm`}>
      <h2 id="profile-heading" className="mb-1 text-base font-semibold">
        Profile
      </h2>
      <ErrorLine error={error} prefix="Could not load the profile" />
      {window && (
        <p className="mb-2 text-xs text-slate-600 dark:text-slate-400">
          {profile?.layer === CORRECTED ? "Corrected layer, " : ""}
          {formatLocalTime(window.from)} to {formatLocalTime(window.to)}, without bad-quality samples
        </p>
      )}
      {profile && !p && <p className="text-slate-600 dark:text-slate-400">No usable samples to profile.</p>}
      {p && (
        <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
          <Row label="Samples">{formatNumber(p.n_samples)}</Row>
          <Row label="Interval">{p.expected_interval_ns ? formatStep(p.expected_interval_ns) : "—"}</Row>
          <Row label="Median">{num(p.median)}</Row>
          <Row label="MAD">{num(p.mad)}</Row>
          <Row label="p0.1 to p99.9">
            {num(p.p001)} to {num(p.p999)}
          </Row>
          <Row label="Min to max">
            {num(p.min)} to {num(p.max)}
          </Row>
          <Row label="Resolution">{num(p.resolution)}</Row>
          <Row label="Noise σ">{num(p.noise_mad)}</Row>
          <Row label="Period">
            {p.dominant_period_ns ? `${formatDuration(p.dominant_period_ns)} (strength ${num(p.seasonal_strength)})` : "none found"}
          </Row>
        </dl>
      )}
      {counts && total > 0 && (
        <p className="mt-2 text-xs">
          Quality:{" "}
          {Object.entries(counts)
            .filter(([, n]) => n > 0)
            .map(([q, n]) => `${q} ${((n / total) * 100).toFixed(1)} %`)
            .join(", ")}
        </p>
      )}
    </section>
  );
}
