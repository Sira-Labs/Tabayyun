import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { buttonClass } from "../../components/Brand";
import {
  KEEP,
  LIKE_DAY_MAX_DAYS,
  MAX_PERIODS,
  MAX_REASON,
  OPERATIONS,
  PREVIOUS_YEAR_MAX,
  correctionErrors,
  correctionKeys,
  correctionsApi,
  formErrors,
  isMethod,
  operationBody,
  operationErrors,
  operationOf,
  operationWords,
  proposalBody,
  withWindow,
  type Correction,
  type CorrectionForm as Model,
  type EstimationPreset,
  type FormField,
  type Keep,
  type OperationBody,
  type OperationField,
  type ProposalBody,
} from "../../corrections";
import type { Range } from "../../seriesChart";
import { ErrorLine, inputClass, linkButtonClass, selectClass } from "../admin/ui";
import { CorrectionPreview } from "./CorrectionPreview";

const mutedClass = "text-slate-600 dark:text-slate-400";
const errorClass = "text-sm text-red-700 dark:text-red-400";
// `buttonClass` in the primary colour (its own background would win over an added one).
const primaryClass =
  "inline-flex min-h-11 items-center justify-center rounded border border-sky-700 bg-sky-700 px-4 py-2 text-sm font-medium text-white hover:bg-sky-800 disabled:opacity-50 dark:border-sky-600 dark:bg-sky-700 dark:hover:bg-sky-600";

type Props = {
  seriesId: string;
  label: string;
  unit: string | null;
  form: Model;
  onForm: (form: Model) => void;
  /** Whether a drag on the chart marks the window. */
  selecting: boolean;
  onSelecting: (on: boolean) => void;
  /** The range the chart shows, for "Use the visible window". */
  visible: Range | null;
  /** The width in pixels the preview's curves are asked for. */
  width: number;
  /** The summary of the finding the window was taken from, when it is still known. */
  findingSummary: string | null;
  /** The estimation presets (spec 057) the form offers (spec 063); empty while they load or
   * when their read failed. */
  presets: EstimationPreset[];
  /** The failed presets read: said in the form, the repair stays usable. */
  presetsError?: unknown;
  /** The proposal was stored. The form is reset and closed by the caller. Not called when
   * the form was changed while the request ran: that newer draft stays. */
  onProposed: (correction: Correction) => void;
  /** Called for every stored proposal, also one whose form has moved on. */
  onStored?: (correction: Correction) => void;
};

/** A labelled field with its message underneath. */
function Field({ id, label, error, hint, children, className = "" }: { id: string; label: string; error?: string; hint?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <div className={`flex min-w-0 flex-col gap-1 text-sm ${className}`}>
      <label htmlFor={id}>{label}</label>
      {children}
      {hint && !error && (
        <p id={`${id}-hint`} className={`text-xs ${mutedClass}`}>
          {hint}
        </p>
      )}
      {error && (
        <p id={`${id}-error`} role="alert" className={errorClass}>
          {error}
        </p>
      )}
    </div>
  );
}

const describedBy = (id: string, error: string | undefined, hint = false) => (error ? `${id}-error` : hint ? `${id}-hint` : undefined);

const MISSING: Partial<Record<FormField, string>> = { window: "mark a window", reason: "give a reason" };

/** "Correct a window": the window (marked on the chart, typed, or the visible one), the
 * repair with its fields, the reason; a preview of what it would do, and the proposal
 * (spec 037). */
export function CorrectionForm({ seriesId, label, unit, form, onForm, selecting, onSelecting, visible, width, findingSummary, presets, presetsError, onProposed, onStored }: Props) {
  const queryClient = useQueryClient();
  // Fields the user has left: their messages show from then on.
  const [touched, setTouched] = useState<ReadonlySet<FormField>>(new Set());
  const touch = (field: FormField) => setTouched((t) => (t.has(field) ? t : new Set(t).add(field)));
  const set = (patch: Partial<Model>) => onForm({ ...form, ...patch });

  const opBody = operationBody(form);
  const opKey = opBody ? JSON.stringify(opBody) : null;
  const body = proposalBody(form);
  const bodyKey = body ? JSON.stringify(body) : null;
  const local = formErrors(form);
  const opInvalid = Object.keys(operationErrors(form)).length > 0;

  const preview = useMutation({
    mutationFn: (v: { body: OperationBody; key: string }) => correctionsApi.preview(seriesId, v.body, width),
  });
  const propose = useMutation({
    mutationFn: (v: { body: ProposalBody; key: string; draft: string }) => correctionsApi.propose(seriesId, v.body),
    onSuccess: (made, sent) => {
      void queryClient.invalidateQueries({ queryKey: correctionKeys.list(seriesId) });
      onStored?.(made);
      // A form that was changed while the request ran is a newer draft: it stays.
      if (latestDraft.current !== sent.draft) return;
      preview.reset();
      setTouched(new Set());
      onProposed(made);
    },
  });
  // The whole form as typed, not the body: a space after the reason is an edit too.
  const draftKey = JSON.stringify(form);
  const latestDraft = useRef(draftKey);
  useEffect(() => {
    latestDraft.current = draftKey;
  });

  // An answer belongs to the form it was asked for: a change of the window, the repair or
  // its fields clears the preview, and the API's messages with it.
  const previewShown = preview.data && preview.variables?.key === opKey ? preview.data : null;
  // With a preset chosen the repair fields are hidden; its step errors land at the preset select.
  const errorOpts = { preset: form.preset !== "" };
  const previewError = preview.error && preview.variables?.key === opKey ? correctionErrors(preview.error, errorOpts) : null;
  const proposeError = propose.error && propose.variables?.key === bodyKey ? correctionErrors(propose.error, errorOpts) : null;
  const err = (field: FormField) => (touched.has(field) ? local[field] : undefined) ?? proposeError?.fields[field] ?? previewError?.fields[field];
  const other = proposeError?.other ?? previewError?.other ?? null;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (body && bodyKey && !propose.isPending) propose.mutate({ body, key: bodyKey, draft: draftKey });
  };
  const askPreview = () => {
    if (opBody && opKey) preview.mutate({ body: opBody, key: opKey });
  };

  const operation = operationOf(form.method);
  const has = (field: OperationField) => operation.fields.includes(field);
  const chosenPreset = presets.find((p) => p.id === form.preset) ?? null;
  const missing = Object.keys(local)
    .map((k) => MISSING[k as FormField] ?? "check the repair's fields")
    .filter((v, i, all) => all.indexOf(v) === i);

  return (
    <form onSubmit={submit} aria-label="Correct a window" noValidate className="space-y-4">
      <fieldset className="space-y-2">
        <legend className="text-sm font-semibold">Window</legend>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            aria-pressed={selecting}
            className={selecting ? primaryClass : buttonClass}
            onClick={() => onSelecting(!selecting)}
          >
            Select on chart
          </button>
          <button type="button" className={buttonClass} disabled={!visible} onClick={() => visible && onForm(withWindow(form, visible))}>
            Use the visible window
          </button>
        </div>
        <p className={`text-xs ${mutedClass}`} aria-live="polite">
          {selecting ? "Drag on the chart to mark the window; the keys and double-click work as before." : "A drag on the chart zooms. Turn on “Select on chart” to mark the window with it."}
        </p>
        <div className="grid gap-2 sm:grid-cols-2">
          <Field id="correction-from" label="From">
            <input
              id="correction-from"
              type="datetime-local"
              step={1}
              className={`${inputClass} w-full min-w-0`}
              value={form.from}
              aria-invalid={err("window") ? true : undefined}
              aria-describedby={err("window") ? "correction-window-error" : undefined}
              onChange={(e) => set({ from: e.target.value })}
              onBlur={() => form.from && form.to && touch("window")}
            />
          </Field>
          <Field id="correction-to" label="To">
            <input
              id="correction-to"
              type="datetime-local"
              step={1}
              className={`${inputClass} w-full min-w-0`}
              value={form.to}
              aria-invalid={err("window") ? true : undefined}
              aria-describedby={err("window") ? "correction-window-error" : undefined}
              onChange={(e) => set({ to: e.target.value })}
              onBlur={() => form.from && form.to && touch("window")}
            />
          </Field>
        </div>
        {err("window") && (
          <p id="correction-window-error" role="alert" className={errorClass}>
            {err("window")}
          </p>
        )}
        {form.findingId && (
          <p className="flex flex-wrap items-center gap-x-2 text-sm">
            <span>From the finding{findingSummary ? `: ${findingSummary}` : " you selected"}</span>
            <button type="button" className={linkButtonClass} onClick={() => set({ findingId: null })}>
              Forget the finding
            </button>
          </p>
        )}
      </fieldset>

      <div className="space-y-2">
        <ErrorLine error={presetsError} prefix="Could not load the estimation presets" />
        {(presets.length > 0 || form.preset !== "") && (
          <div className="space-y-1">
            <Field
              id="correction-preset"
              label="Estimation preset"
              error={err("preset")}
              hint="A standard's estimation methods in their published order; the codes name what the correction used."
            >
              <select
                id="correction-preset"
                className={`${selectClass} min-h-11 w-full min-w-0 sm:max-w-md`}
                value={form.preset}
                aria-invalid={err("preset") ? true : undefined}
                aria-describedby={describedBy("correction-preset", err("preset"), true)}
                onChange={(e) => set({ preset: e.target.value })}
              >
                <option value="">None — choose a repair</option>
                {presets.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.name} — {p.standard}
                  </option>
                ))}
                {/* A stored preset correction keeps its preset visible, by its id, when the
                    presets could not be loaded; None clears it. */}
                {form.preset !== "" && !chosenPreset && <option value={form.preset}>{form.preset}</option>}
              </select>
            </Field>
            {chosenPreset && (
              <div className={`space-y-1 text-xs ${mutedClass}`}>
                <p>{chosenPreset.summary}</p>
                <ul aria-label="Preset steps" className="list-disc space-y-0.5 pl-5">
                  {chosenPreset.steps.map((step, i) => (
                    <li key={`${step.method}-${i}`}>
                      {operationWords(step.method, step.params)} — code <span className="font-mono">{step.code}</span>
                      {step.source && ` — ${step.source}`}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
        {!form.preset && (
          <>
        <Field id="correction-method" label="Repair" error={err("method")} hint={operation.help}>
          <select
            id="correction-method"
            className={`${selectClass} min-h-11 w-full min-w-0 sm:max-w-md`}
            value={form.method}
            aria-describedby={describedBy("correction-method", err("method"), true)}
            onChange={(e) => isMethod(e.target.value) && set({ method: e.target.value })}
          >
            {OPERATIONS.map((o) => (
              <option key={o.method} value={o.method}>
                {o.label}
              </option>
            ))}
          </select>
        </Field>
        {operation.fields.length > 0 && (
          <div className="grid gap-2 sm:grid-cols-2">
            {has("min") && (
              <Field id="correction-min" label={`Minimum${unit ? ` (${unit})` : ""}`} error={err("min")}>
                <input
                  id="correction-min"
                  inputMode="decimal"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.min}
                  aria-invalid={err("min") ? true : undefined}
                  aria-describedby={describedBy("correction-min", err("min"))}
                  onChange={(e) => set({ min: e.target.value })}
                  onBlur={() => touch("min")}
                />
              </Field>
            )}
            {has("max") && (
              <Field id="correction-max" label={`Maximum${unit ? ` (${unit})` : ""}`} error={err("max")}>
                <input
                  id="correction-max"
                  inputMode="decimal"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.max}
                  aria-invalid={err("max") ? true : undefined}
                  aria-describedby={describedBy("correction-max", err("max"))}
                  onChange={(e) => set({ max: e.target.value })}
                  onBlur={() => touch("max")}
                />
              </Field>
            )}
            {has("keep") && (
              <Field id="correction-keep" label="Keep" error={err("keep")} hint="The mean is taken over the usable values.">
                <select
                  id="correction-keep"
                  className={`${selectClass} min-h-11 w-full min-w-0`}
                  value={form.keep}
                  aria-describedby={describedBy("correction-keep", err("keep"), true)}
                  onChange={(e) => set({ keep: e.target.value as Keep })}
                >
                  {KEEP.map((k) => (
                    <option key={k} value={k}>
                      {k === "mean" ? "one sample with the mean" : `the ${k}`}
                    </option>
                  ))}
                </select>
              </Field>
            )}
            {has("maxGap") && (
              <Field id="correction-max-gap" label="Largest gap to fill" error={err("maxGap")} hint="A duration such as 15m, 1h or 1d; empty fills every gap.">
                <input
                  id="correction-max-gap"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.maxGap}
                  placeholder="1h"
                  aria-invalid={err("maxGap") ? true : undefined}
                  aria-describedby={describedBy("correction-max-gap", err("maxGap"), true)}
                  onChange={(e) => set({ maxGap: e.target.value })}
                  onBlur={() => touch("maxGap")}
                />
              </Field>
            )}
            {has("days") && (
              <Field id="correction-days" label="Days before and after" error={err("days")} hint={`1 to ${LIKE_DAY_MAX_DAYS}.`}>
                <input
                  id="correction-days"
                  inputMode="numeric"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.days}
                  aria-invalid={err("days") ? true : undefined}
                  aria-describedby={describedBy("correction-days", err("days"), true)}
                  onChange={(e) => set({ days: e.target.value })}
                  onBlur={() => touch("days")}
                />
              </Field>
            )}
            {has("sameWeekday") && (
              <div className="flex flex-col justify-center gap-1 text-sm">
                <label className="flex min-h-11 items-center gap-2">
                  <input type="checkbox" className="h-4 w-4" checked={form.sameWeekday} onChange={(e) => set({ sameWeekday: e.target.checked })} />
                  Same weekday only
                </label>
                {err("sameWeekday") && (
                  <p role="alert" className={errorClass}>
                    {err("sameWeekday")}
                  </p>
                )}
              </div>
            )}
            {has("period") && (
              <Field
                id="correction-period"
                label="Period of the rhythm"
                error={err("period")}
                hint={form.method === "impute.kalman" ? "A duration such as 1d or 7d; empty fills from the level alone." : "A duration such as 1d or 7d; empty is one day."}
              >
                <input
                  id="correction-period"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.period}
                  placeholder="1d"
                  aria-invalid={err("period") ? true : undefined}
                  aria-describedby={describedBy("correction-period", err("period"), true)}
                  onChange={(e) => set({ period: e.target.value })}
                  onBlur={() => touch("period")}
                />
              </Field>
            )}
            {has("periods") && (
              <Field id="correction-periods" label="Periods before and after" error={err("periods")} hint={`1 to ${MAX_PERIODS}.`}>
                <input
                  id="correction-periods"
                  inputMode="numeric"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.periods}
                  aria-invalid={err("periods") ? true : undefined}
                  aria-describedby={describedBy("correction-periods", err("periods"), true)}
                  onChange={(e) => set({ periods: e.target.value })}
                  onBlur={() => touch("periods")}
                />
              </Field>
            )}
            {has("binWidth") && (
              <Field id="correction-bin-width" label="Wind-speed bin (m/s)" error={err("binWidth")} hint="The width of a bin of the power curve.">
                <input
                  id="correction-bin-width"
                  inputMode="decimal"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.binWidth}
                  aria-invalid={err("binWidth") ? true : undefined}
                  aria-describedby={describedBy("correction-bin-width", err("binWidth"), true)}
                  onChange={(e) => set({ binWidth: e.target.value })}
                  onBlur={() => touch("binWidth")}
                />
              </Field>
            )}
            {has("minBin") && (
              <Field id="correction-min-bin" label="Pairs a bin needs" error={err("minBin")} hint="Samples of power and wind speed a bin must hold to count.">
                <input
                  id="correction-min-bin"
                  inputMode="numeric"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.minBin}
                  aria-invalid={err("minBin") ? true : undefined}
                  aria-describedby={describedBy("correction-min-bin", err("minBin"), true)}
                  onChange={(e) => set({ minBin: e.target.value })}
                  onBlur={() => touch("minBin")}
                />
              </Field>
            )}
            {has("years") && (
              <Field id="correction-years" label="Years back" error={err("years")} hint={`1 to ${PREVIOUS_YEAR_MAX}.`}>
                <input
                  id="correction-years"
                  inputMode="numeric"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.years}
                  aria-invalid={err("years") ? true : undefined}
                  aria-describedby={describedBy("correction-years", err("years"), true)}
                  onChange={(e) => set({ years: e.target.value })}
                  onBlur={() => touch("years")}
                />
              </Field>
            )}
            {has("grid") && (
              <Field id="correction-grid" label="Grid step" error={err("grid")} hint="A duration such as 15m, 1h or 1d.">
                <input
                  id="correction-grid"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.grid}
                  placeholder="15m"
                  aria-invalid={err("grid") ? true : undefined}
                  aria-describedby={describedBy("correction-grid", err("grid"), true)}
                  onChange={(e) => set({ grid: e.target.value })}
                  onBlur={() => touch("grid")}
                />
              </Field>
            )}
            {has("scale") && (
              <Field id="correction-scale" label="Scale" error={err("scale")}>
                <input
                  id="correction-scale"
                  inputMode="decimal"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.scale}
                  aria-invalid={err("scale") ? true : undefined}
                  aria-describedby={describedBy("correction-scale", err("scale"))}
                  onChange={(e) => set({ scale: e.target.value })}
                  onBlur={() => touch("scale")}
                />
              </Field>
            )}
            {has("offset") && (
              <Field id="correction-offset" label={`Offset${unit ? ` (${unit})` : ""}`} error={err("offset")}>
                <input
                  id="correction-offset"
                  inputMode="decimal"
                  className={`${inputClass} w-full min-w-0`}
                  value={form.offset}
                  aria-invalid={err("offset") ? true : undefined}
                  aria-describedby={describedBy("correction-offset", err("offset"))}
                  onChange={(e) => set({ offset: e.target.value })}
                  onBlur={() => touch("offset")}
                />
              </Field>
            )}
          </div>
        )}
          </>
        )}
      </div>

      <Field
        id="correction-reason"
        label="Reason"
        error={err("reason")}
        hint={`Why this correction is right; it is kept with it. ${form.reason.trim().length} of ${MAX_REASON} characters.`}
      >
        <textarea
          id="correction-reason"
          rows={2}
          required
          className={`${inputClass} w-full min-w-0 py-2`}
          value={form.reason}
          aria-invalid={err("reason") ? true : undefined}
          aria-describedby={describedBy("correction-reason", err("reason"), true)}
          onChange={(e) => set({ reason: e.target.value })}
          onBlur={() => touch("reason")}
        />
      </Field>

      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className={buttonClass} disabled={opInvalid || preview.isPending} onClick={askPreview}>
          {preview.isPending ? "Previewing…" : "Preview"}
        </button>
        <button
          type="submit"
          className={primaryClass}
          disabled={!body || propose.isPending}
          aria-describedby={body ? undefined : "correction-missing"}
        >
          {propose.isPending ? "Proposing…" : "Propose"}
        </button>
        {!body && (
          <p id="correction-missing" className={`text-xs ${mutedClass}`}>
            To propose: {missing.join(", ")}.
          </p>
        )}
      </div>
      {other && (
        <p role="alert" className={errorClass}>
          {other}
        </p>
      )}
      {previewShown && <CorrectionPreview preview={previewShown} label={label} unit={unit} />}
    </form>
  );
}
