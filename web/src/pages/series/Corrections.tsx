import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import { buttonClass } from "../../components/Brand";
import {
  STALE_TEXT,
  STATUS_WORDS,
  WIND_SPEED_KEY,
  bodyOfCorrection,
  correctionKeys,
  correctionPolling,
  correctionsApi,
  countsSentence,
  decisionErrorText,
  isStale,
  operationWords,
  presetNameOf,
  substitutionWords,
  type Correction,
  type CorrectionForm as Model,
  type CorrectionStatus,
  type EstimationPreset,
} from "../../corrections";
import { formatDuration, formatLocalTime } from "../../format";
import type { AwaitedPublication } from "../../publishing";
import type { Layer, Range } from "../../seriesChart";
import { ErrorLine, dangerButtonClass, inputClass, panelClass } from "../admin/ui";
import { CorrectionForm } from "./CorrectionForm";
import { CorrectionPreview, RangesTable } from "./CorrectionPreview";
import { DownloadMenu, Published } from "./Publish";

const mutedClass = "text-slate-600 dark:text-slate-400";

const STATUS_CLASS: Record<CorrectionStatus, string> = {
  proposed: "bg-slate-200 text-slate-900 dark:bg-slate-700 dark:text-slate-100",
  computed: "bg-sky-700 text-white",
  failed: "bg-red-700 text-white",
  approved: "bg-emerald-700 text-white",
  rejected: "bg-amber-300 text-slate-900",
};

/** A correction's state as a coloured label; the title says it in words. */
export function CorrectionStatusBadge({ status }: { status: CorrectionStatus }) {
  return (
    <span title={STATUS_WORDS[status]} className={`rounded px-2 py-0.5 text-xs font-medium ${STATUS_CLASS[status] ?? ""}`}>
      {status}
    </span>
  );
}

/** The estimation presets of `GET /api/corrections/presets` (spec 057), read once and kept
 * for five minutes; the form offers them (spec 063), the list names a substitution by them. */
function useEstimationPresets() {
  return useQuery({
    queryKey: correctionKeys.presets(),
    queryFn: correctionsApi.presets,
    staleTime: 300_000,
  });
}

/** The series' corrections, newest first; read every two seconds while one is being computed. */
export function useCorrections(seriesId: string) {
  return useQuery({
    queryKey: correctionKeys.list(seriesId),
    queryFn: () => correctionsApi.list(seriesId),
    refetchInterval: (q) => (q.state.data?.items.some((c) => c.status === "proposed") ? correctionPolling.intervalMs : false),
  });
}

const who = (p: Correction["proposed_by"]) => p?.name ?? "someone who has left";
const windowOf = (c: Correction) => ({ from: Number(c.window.from), to: Number(c.window.to) });

type Props = {
  seriesId: string;
  label: string;
  unit: string | null;
  /** Editors correct and decide; everybody reads the list. */
  canWrite: boolean;
  form: Model;
  onForm: (form: Model) => void;
  formOpen: boolean;
  onFormOpen: (open: boolean) => void;
  selecting: boolean;
  onSelecting: (on: boolean) => void;
  visible: Range | null;
  /** The layer of the chart on screen: a download is of it. */
  layer: Layer;
  /** Whether the series is known to have a corrected layer by its corrected score; the list
   * below holds only the newest corrections, and a fresh approval is not scored yet. */
  hasCorrectedScore: boolean;
  width: number | null;
  findingSummary: string | null;
  /** Counts up when the form was filled from elsewhere (a finding): it then takes the focus. */
  focusKey: number;
  onProposeAgain: (correction: Correction) => void;
  onApproved: (correction: Correction) => void;
  onProposed: (correction: Correction) => void;
};

/** The series page's "Corrections" section: the form for editors and the list for everybody
 * (spec 037); the download and the series' publications (spec 038). */
export function Corrections(props: Props) {
  const { seriesId, canWrite, formOpen, onFormOpen, focusKey } = props;
  const corrections = useCorrections(seriesId);
  const presetsRead = useEstimationPresets();
  const presets = presetsRead.data?.items ?? [];
  const [openId, setOpenId] = useState<string | null>(null);
  const [status, setStatus] = useState("");
  const [awaited, setAwaited] = useState<AwaitedPublication | null>(null);
  const formHeading = useRef<HTMLHeadingElement>(null);
  const items = corrections.data?.items ?? [];

  useEffect(() => {
    if (focusKey === 0) return;
    formHeading.current?.focus();
    formHeading.current?.scrollIntoView?.({ block: "nearest" });
  }, [focusKey]);

  return (
    <section aria-labelledby="corrections-heading" className={`${panelClass} space-y-3`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="corrections-heading" className="text-base font-semibold">
          Corrections
        </h2>
        <div className="flex flex-wrap items-center gap-2">
          <DownloadMenu seriesId={seriesId} layer={props.layer} range={props.visible} />
          {canWrite && (
            <button type="button" className={buttonClass} aria-expanded={formOpen} onClick={() => onFormOpen(!formOpen)}>
              Correct a window
            </button>
          )}
        </div>
      </div>
      <p className={`text-sm ${mutedClass}`}>
        A correction repairs a window as a new version of the corrected layer; the raw data is never changed. Any editor of the workspace approves
        or rejects it, also their own.
      </p>
      {canWrite && formOpen && (
        <div className="space-y-3 rounded border border-slate-200 p-3 dark:border-slate-800">
          <h3 ref={formHeading} tabIndex={-1} className="text-sm font-semibold focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-600">
            Correct a window
          </h3>
          <CorrectionForm
            seriesId={seriesId}
            label={props.label}
            unit={props.unit}
            form={props.form}
            onForm={props.onForm}
            selecting={props.selecting}
            onSelecting={props.onSelecting}
            visible={props.visible}
            width={props.width ?? 800}
            findingSummary={props.findingSummary}
            presets={presets}
            presetsError={presetsRead.error}
            onStored={(made) => setStatus(`Correction proposed as version ${made.version}.`)}
            onProposed={(made) => {
              setOpenId(made.id);
              props.onProposed(made);
              onFormOpen(false);
            }}
          />
        </div>
      )}
      <p role="status" aria-live="polite" className={status ? "text-sm" : "sr-only"}>
        {status}
      </p>
      <ErrorLine error={corrections.error} prefix="Could not load the corrections" />
      {corrections.isPending ? (
        <p className={`text-sm ${mutedClass}`}>Loading…</p>
      ) : items.length === 0 && !corrections.error ? (
        <p className={`text-sm ${mutedClass}`}>No corrections yet.</p>
      ) : (
        <ul aria-label="Corrections of this series" className="divide-y divide-slate-200 dark:divide-slate-800">
          {items.map((c) => (
            <CorrectionItem
              key={c.id}
              correction={c}
              open={openId === c.id}
              onToggle={() => setOpenId(openId === c.id ? null : c.id)}
              canWrite={canWrite}
              label={props.label}
              unit={props.unit}
              width={props.width ?? 800}
              presets={presets}
              onProposeAgain={props.onProposeAgain}
              onApproved={(approved) => {
                // The approval's job publishes the series: look for its publications for a while.
                setAwaited({ correctionId: approved.id, since: Date.now() });
                props.onApproved(approved);
              }}
            />
          ))}
        </ul>
      )}
      <Published
        seriesId={seriesId}
        canWrite={canWrite}
        hasCorrected={props.hasCorrectedScore || items.some((c) => c.status === "approved")}
        waiting={awaited}
      />
    </section>
  );
}

type ItemProps = {
  correction: Correction;
  open: boolean;
  onToggle: () => void;
  canWrite: boolean;
  label: string;
  unit: string | null;
  width: number;
  /** The estimation presets, to name a correction's substitution (spec 063). */
  presets: EstimationPreset[];
  onProposeAgain: (correction: Correction) => void;
  onApproved: (correction: Correction) => void;
};

/** A correction's repair in words: its preset and substitution codes for a preset correction
 * (spec 063), else its operation with the parameters that were set. */
function repairWords(c: Correction, presets: EstimationPreset[]): string {
  if (c.substitution) return substitutionWords(c.substitution, presetNameOf(c.substitution.preset, presets));
  return operationWords(c.method, c.params);
}

/** One correction: a line that opens its detail. */
function CorrectionItem({ correction: c, open, onToggle, ...rest }: ItemProps) {
  const window = windowOf(c);
  const detailId = `correction-${c.id}`;
  return (
    <li>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={open ? detailId : undefined}
        onClick={onToggle}
        className="flex w-full flex-col gap-1 rounded px-2 py-2 text-left text-sm hover:bg-slate-50 dark:hover:bg-slate-800"
      >
        <span className="flex flex-wrap items-center gap-2">
          <span className="font-medium">Version {c.version}</span>
          <CorrectionStatusBadge status={c.status} />
          <span>{repairWords(c, rest.presets)}</span>
        </span>
        <span className={`text-xs ${mutedClass}`}>
          {formatLocalTime(window.from)} to {formatLocalTime(window.to)} ({formatDuration(window.to - window.from)}) · proposed by {who(c.proposed_by)},{" "}
          {formatLocalTime(c.created_at)}
        </span>
        {c.stats && <span>{countsSentence(c.stats)}</span>}
        {c.status === "proposed" && <span className={mutedClass}>Being computed…</span>}
        {c.error && <span className="text-red-700 dark:text-red-400">Failed: {c.error}</span>}
      </button>
      {open && (
        <div id={detailId} className="px-2 pb-3">
          <CorrectionDetail correction={c} {...rest} />
        </div>
      )}
    </li>
  );
}

/** Reason, ranges, decision and, while it is not decided, the preview and the decision buttons. */
function CorrectionDetail({ correction: c, canWrite, label, unit, width, presets, onProposeAgain, onApproved }: Omit<ItemProps, "open" | "onToggle">) {
  const queryClient = useQueryClient();
  const [note, setNote] = useState("");
  // The list's row decides what is shown; the single read adds the ranges and follows the row.
  const detail = useQuery({
    queryKey: [...correctionKeys.detail(c.id), c.status],
    queryFn: () => correctionsApi.get(c.id),
  });
  const undecided = c.status === "proposed" || c.status === "computed";
  const body = bodyOfCorrection(c);
  const preview = useQuery({
    queryKey: correctionKeys.preview(c.id, width),
    queryFn: () => correctionsApi.preview(c.series_id, body!, width),
    enabled: canWrite && undecided && body !== null,
    staleTime: 60_000,
  });

  const refresh = () => {
    // The series' key holds the series itself (its scores), the chart, the profile, the
    // findings and this list.
    void queryClient.invalidateQueries({ queryKey: ["series", c.series_id] });
    // Approving an imputation or substitution changes the estimated share, which is keyed
    // under series-groups (spec 062).
    void queryClient.invalidateQueries({ queryKey: ["series-groups"] });
    void queryClient.invalidateQueries({ queryKey: correctionKeys.detail(c.id) });
  };
  const decide = useMutation({
    mutationFn: (action: "approve" | "reject") => correctionsApi[action](c.id, note.trim() || null),
    onSuccess: (decided) => {
      refresh();
      if (decided.status === "approved") onApproved(decided);
    },
    // A refusal means the list is out of date.
    onError: () => void queryClient.invalidateQueries({ queryKey: correctionKeys.list(c.series_id) }),
  });
  const stale = isStale(decide.error);
  const ranges = detail.data?.ranges;
  // The wind-speed series a power curve was made from, as the server recorded it (spec 066).
  const windSpeed = c.params[WIND_SPEED_KEY];
  const noteId = `correction-note-${c.id}`;

  return (
    <div className="space-y-3 rounded border border-slate-200 p-3 text-sm dark:border-slate-800">
      <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
        <dt className={mutedClass}>Reason</dt>
        <dd className="whitespace-pre-wrap break-words">{c.reason}</dd>
        {c.substitution && (
          <>
            <dt className={mutedClass}>Substitution</dt>
            <dd>{substitutionWords(c.substitution, presetNameOf(c.substitution.preset, presets))}</dd>
          </>
        )}
        {typeof windSpeed === "string" && (
          <>
            <dt className={mutedClass}>Wind speed</dt>
            <dd>
              from{" "}
              <Link to="/series/$seriesId" params={{ seriesId: windSpeed }} className="text-sky-800 underline underline-offset-2 dark:text-sky-300">
                the turbine's wind-speed series
              </Link>
            </dd>
          </>
        )}
        <dt className={mutedClass}>Proposed</dt>
        <dd>
          by {who(c.proposed_by)}, {formatLocalTime(c.created_at)}
        </dd>
        {c.status !== "proposed" && c.status !== "failed" && (
          <>
            <dt className={mutedClass}>Built on</dt>
            <dd>{c.base_version === null ? "the raw layer" : `the corrected layer, version ${c.base_version}`}</dd>
          </>
        )}
        {c.decided_at && (
          <>
            <dt className={mutedClass}>{c.status === "approved" ? "Approved" : "Rejected"}</dt>
            <dd>
              by {who(c.decided_by)}, {formatLocalTime(c.decided_at)}
              {c.decision_note ? <span className="block whitespace-pre-wrap break-words">Note: {c.decision_note}</span> : null}
            </dd>
          </>
        )}
      </dl>
      <ErrorLine error={detail.error} prefix="Could not load the correction" />
      {ranges && c.status !== "proposed" && c.status !== "failed" && (
        <div className="space-y-1">
          <h4 className="font-semibold">Touched ranges</h4>
          <RangesTable ranges={ranges} caption={`Ranges version ${c.version} touches`} />
        </div>
      )}
      {canWrite && undecided && (
        <div className="space-y-1">
          <h4 className="font-semibold">Preview</h4>
          {preview.isPending && <p className={mutedClass}>Loading the preview…</p>}
          <ErrorLine error={preview.error} prefix="Could not preview it" />
          {preview.data && <CorrectionPreview preview={preview.data} label={label} unit={unit} />}
        </div>
      )}
      {canWrite && undecided && (
        <div className="space-y-2">
          <label htmlFor={noteId} className="flex flex-col gap-1">
            Note (optional)
            <input id={noteId} className={`${inputClass} w-full min-w-0`} maxLength={2000} value={note} onChange={(e) => setNote(e.target.value)} />
          </label>
          <div className="flex flex-wrap gap-2">
            {c.status === "computed" && (
              <button
                type="button"
                className="inline-flex min-h-11 items-center justify-center rounded border border-emerald-700 bg-emerald-700 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-800 disabled:opacity-50 dark:hover:bg-emerald-600"
                disabled={decide.isPending}
                onClick={() => decide.mutate("approve")}
              >
                Approve
              </button>
            )}
            <button type="button" className={`${dangerButtonClass} min-h-11`} disabled={decide.isPending} onClick={() => decide.mutate("reject")}>
              Reject
            </button>
          </div>
        </div>
      )}
      {decide.error && (
        <p role="alert" className="text-amber-800 dark:text-amber-300">
          {stale ? STALE_TEXT : `Could not decide it: ${decisionErrorText(decide.error)}`}
        </p>
      )}
      {stale && (
        <button type="button" className={buttonClass} onClick={() => onProposeAgain(c)}>
          Propose again
        </button>
      )}
      {!canWrite && undecided && <p className={mutedClass}>An editor of the workspace approves or rejects it.</p>}
    </div>
  );
}
