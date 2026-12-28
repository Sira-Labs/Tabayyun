import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { buttonClass } from "../../components/Brand";
import { formatDuration, formatLocalTime } from "../../format";
import {
  MAX_NOTE,
  MAX_WINDOWS,
  formOfModes,
  idleText,
  modesApi,
  modesOf,
  modesOfForm,
  type ModeName,
  type ModesForm,
  type OperatingModes,
  type WindowDraft,
} from "../../operatingModes";
import type { Series } from "../../types";
import { ErrorLine, inputClass, linkButtonClass, panelClass, selectClass } from "../admin/ui";

const mutedClass = "text-slate-600 dark:text-slate-400";

/** The definition in words, with its maintenance windows. */
function Definition({ modes }: { modes: OperatingModes | null }) {
  if (!modes) return <span>none defined</span>;
  const windows = modes.maintenance ?? [];
  return (
    <div className="space-y-1">
      {modes.idle && <p>{idleText(modes.idle)}</p>}
      {windows.length > 0 && (
        <ul aria-label="Maintenance windows" className="space-y-0.5">
          {windows.map((w, i) => (
            <li key={i}>
              maintenance {formatLocalTime(w.from)} to {formatLocalTime(w.to)}
              {w.note ? ` (${w.note})` : ""}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** The series' operating modes in the metadata panel (spec 090): the definition for every
 * reader, and for an editor the form that changes it. */
export function OperatingModesField({ series, canWrite }: { series: Series; canWrite: boolean }) {
  const client = useQueryClient();
  const modes = modesOf(series.metadata);
  // The form while it is open; null when it is closed.
  const [form, setForm] = useState<ModesForm | null>(null);
  const [invalid, setInvalid] = useState<string | null>(null);
  const save = useMutation({
    // The series and the form that was sent travel with the request: a save that answers
    // after the page shows another series, or after the form changed, must not touch them.
    mutationFn: (sent: { seriesId: string; modes: OperatingModes | null; form: ModesForm }) => modesApi.save(sent.seriesId, sent.modes),
    onSuccess: (_series, sent) => {
      // A form that was edited while the request ran stays open with what was typed.
      setForm((now) => (now === sent.form ? null : now));
      // Returned, so the mutation is pending until the page shows the stored definition.
      return client.invalidateQueries({ queryKey: ["series", sent.seriesId] });
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!form) return;
    const made = modesOfForm(form);
    if ("error" in made) return setInvalid(made.error);
    setInvalid(null);
    save.mutate({ seriesId: series.id, modes: made.modes, form });
  };
  const edit = (next: ModesForm) => {
    setInvalid(null);
    setForm(next);
  };
  if (!form) {
    return (
      <div className="space-y-1">
        <Definition modes={modes} />
        {canWrite && (
          <button
            type="button"
            className={linkButtonClass}
            onClick={() => {
              save.reset();
              edit(formOfModes(modes));
            }}
          >
            Edit operating modes
          </button>
        )}
      </div>
    );
  }
  const setWindow = (index: number, patch: Partial<WindowDraft>) =>
    edit({ ...form, windows: form.windows.map((w, i) => (i === index ? { ...w, ...patch } : w)) });
  return (
    <form onSubmit={submit} aria-label="Operating modes" className="space-y-3">
      <fieldset className="space-y-2">
        <legend className="font-medium">Idle</legend>
        <label className="flex flex-col gap-1">
          The asset is idle when the value is
          <select
            aria-label="Idle when the value is"
            className={selectClass}
            value={form.side}
            onChange={(e) => edit({ ...form, side: e.target.value as ModesForm["side"] })}
          >
            <option value="none">never (no idle mode)</option>
            <option value="below">at or below</option>
            <option value="above">at or above</option>
          </select>
        </label>
        {form.side !== "none" && (
          <>
            <label className="flex flex-col gap-1">
              Idle threshold{series.unit ? ` (${series.unit})` : ""}
              <input className={inputClass} inputMode="decimal" value={form.threshold} onChange={(e) => edit({ ...form, threshold: e.target.value })} />
            </label>
            <label className="flex flex-col gap-1">
              Minimum duration
              <input
                className={inputClass}
                aria-describedby="idle-min-duration-hint"
                value={form.minDuration}
                onChange={(e) => edit({ ...form, minDuration: e.target.value })}
              />
            </label>
            <p id="idle-min-duration-hint" className={`text-xs ${mutedClass}`}>
              30s to 30d, such as 10m. A shorter stretch is a dip and stays running.
            </p>
          </>
        )}
      </fieldset>
      <fieldset className="space-y-2">
        <legend className="font-medium">Maintenance windows</legend>
        {form.windows.length === 0 && <p className={mutedClass}>None.</p>}
        <ol className="space-y-3">
          {form.windows.map((w, i) => (
            <li key={i} className="space-y-1 rounded border border-slate-200 p-2 dark:border-slate-800">
              <label className="flex flex-col gap-1">
                From
                <input
                  type="datetime-local"
                  aria-label={`Maintenance window ${i + 1}: from`}
                  className={inputClass}
                  value={w.from}
                  onChange={(e) => setWindow(i, { from: e.target.value })}
                />
              </label>
              <label className="flex flex-col gap-1">
                To
                <input
                  type="datetime-local"
                  aria-label={`Maintenance window ${i + 1}: to`}
                  className={inputClass}
                  value={w.to}
                  onChange={(e) => setWindow(i, { to: e.target.value })}
                />
              </label>
              <label className="flex flex-col gap-1">
                Note
                <input
                  aria-label={`Maintenance window ${i + 1}: note`}
                  className={inputClass}
                  maxLength={MAX_NOTE}
                  value={w.note}
                  onChange={(e) => setWindow(i, { note: e.target.value })}
                />
              </label>
              <button
                type="button"
                className={linkButtonClass}
                aria-label={`Remove maintenance window ${i + 1}`}
                onClick={() => edit({ ...form, windows: form.windows.filter((_, k) => k !== i) })}
              >
                Remove
              </button>
            </li>
          ))}
        </ol>
        <button
          type="button"
          className={linkButtonClass}
          disabled={form.windows.length >= MAX_WINDOWS}
          onClick={() => edit({ ...form, windows: [...form.windows, { from: "", to: "", note: "" }] })}
        >
          Add maintenance window
        </button>
      </fieldset>
      {invalid && (
        <p role="alert" className="text-red-700 dark:text-red-400">
          {invalid}
        </p>
      )}
      <ErrorLine error={save.error} prefix="Could not save the operating modes" />
      <div className="flex flex-wrap gap-2">
        <button type="submit" className={buttonClass} disabled={save.isPending}>
          Save operating modes
        </button>
        <button type="button" className={linkButtonClass} onClick={() => setForm(null)}>
          Cancel
        </button>
      </div>
    </form>
  );
}

const MODES: ModeName[] = ["running", "idle", "maintenance"];
const percent = (share: number) => `${(share * 100).toFixed(1)} %`;

/** The modes of the chart's window (spec 090): the share of its samples in each mode and its
 * idle and maintenance windows, newest first. Shown for a series that defines modes. */
export function ModesPanel({ seriesId, range }: { seriesId: string; range: { from: number; to: number } | null }) {
  const modes = useQuery({
    queryKey: ["series", seriesId, "modes", range?.from, range?.to],
    queryFn: () => modesApi.get(seriesId, range),
    // No previous range's answer as a placeholder: its shares would stand under this range.
    enabled: range !== null,
  });
  const found = modes.data;
  return (
    <section aria-labelledby="modes-heading" className={`${panelClass} space-y-2 text-sm`}>
      <h2 id="modes-heading" className="text-base font-semibold">
        Operating modes
      </h2>
      <ErrorLine error={modes.error} prefix="Could not load the operating modes" />
      {modes.isPending && range !== null && <p className={mutedClass}>Loading…</p>}
      {found?.defined && (
        <>
          <p className={`text-xs ${mutedClass}`}>Of the samples in the range shown:</p>
          <dl aria-label="Share of the samples in each mode" className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 tabular-nums">
            {MODES.map((mode) => (
              <div key={mode} className="contents">
                <dt className={mutedClass}>{mode}</dt>
                <dd>{percent(found.shares[mode])}</dd>
              </div>
            ))}
          </dl>
          {found.windows.length === 0 ? (
            <p className={mutedClass}>No idle or maintenance window in this range.</p>
          ) : (
            <ul aria-label="Idle and maintenance windows" className="divide-y divide-slate-200 dark:divide-slate-800">
              {found.windows.map((w) => (
                <li key={`${w.mode} ${w.from}`} className="py-1">
                  <span className="font-medium">{w.mode}</span> {formatLocalTime(Number(w.from))}
                  <span className={mutedClass}> · {formatDuration(Number(w.to) - Number(w.from))}</span>
                </li>
              ))}
            </ul>
          )}
          {found.truncated && <p className={mutedClass}>Only the newest {found.windows.length} windows are listed. Zoom in to see the others.</p>}
        </>
      )}
    </section>
  );
}
