// The form of a new or existing report (spec 048): name, window, asset prefix, source,
// schedule, recipients, enabled.
import { useQuery } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { buttonClass } from "../../components/Brand";
import { WINDOWS, type WindowDays } from "../../overview";
import {
  MAX_ASSET,
  MAX_NAME,
  MAX_RECIPIENTS,
  REPORT_SCHEDULE_PRESETS,
  formOf,
  reportErrors,
  validateForm,
  windowWords,
  type Report,
  type ReportField,
  type ReportFormModel,
} from "../../reports";
import { sourcesApi } from "../../sources";
import { describeCron } from "../../suiteSchedule";
import { ErrorLine, inputClass, panelClass, selectClass } from "../admin/ui";
import { FieldError, mutedClass } from "../suites/parts";

type Props = {
  /** The report being edited; absent for a new one. */
  report?: Report;
  submitLabel: string;
  pending: boolean;
  /** The failed create or update, shown at its fields. */
  error: unknown;
  onSubmit: (form: ReportFormModel) => void;
};

/** The report form. It checks only what it can without the API (a name, five cron fields,
 * ten recipients); the API's 422 and 409 are shown at their fields. */
export function ReportForm({ report, submitLabel, pending, error, onSubmit }: Props) {
  const sources = useQuery({ queryKey: ["sources", "list"], queryFn: sourcesApi.list });
  const [form, setForm] = useState<ReportFormModel>(() => formOf(report));
  const [local, setLocal] = useState<Partial<Record<ReportField, string>>>({});
  const api = reportErrors(error);
  // Fields changed since the form was last checked, and since the API was last asked: their
  // errors are stale. The API's stay hidden until a request carries the new values.
  const [edited, setEdited] = useState<ReadonlySet<ReportField>>(new Set());
  const [unsent, setUnsent] = useState<ReadonlySet<ReportField>>(new Set());
  const set = <K extends keyof ReportFormModel>(key: K, value: ReportFormModel[K]) => {
    setForm((f) => ({ ...f, [key]: value }));
    const field: ReportField = key === "sourceId" ? "source_id" : key;
    setEdited((seen) => new Set(seen).add(field));
    setUnsent((seen) => new Set(seen).add(field));
  };
  const err = (field: ReportField) =>
    (edited.has(field) ? undefined : local[field]) ?? (unsent.has(field) ? undefined : api.fields[field]);
  const described = (id: string, field: ReportField, ...more: string[]) => ({
    "aria-invalid": err(field) ? (true as const) : undefined,
    "aria-describedby": [err(field) ? `${id}-error` : null, ...more].filter(Boolean).join(" ") || undefined,
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validateForm(form);
    setLocal(found);
    setEdited(new Set());
    if (Object.keys(found).length > 0) return;
    setUnsent(new Set());
    onSubmit(form);
  };

  const schedule = form.schedule.trim();
  const items = sources.data?.items ?? [];
  return (
    <form onSubmit={submit} noValidate className="space-y-4">
      <div className={`${panelClass} space-y-4`}>
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="flex flex-col gap-1 text-sm">
            <label htmlFor="report-name">Name</label>
            <input
              id="report-name"
              maxLength={MAX_NAME}
              className={inputClass}
              value={form.name}
              {...described("report-name", "name")}
              onChange={(e) => set("name", e.target.value)}
            />
            <FieldError id="report-name-error" message={err("name")} />
          </div>
          <div className="flex flex-col gap-1 text-sm">
            <label htmlFor="report-days">Window</label>
            <select
              id="report-days"
              className={`${selectClass} min-h-11`}
              value={form.days}
              {...described("report-days", "days", "report-days-hint")}
              onChange={(e) => set("days", Number(e.target.value) as WindowDays)}
            >
              {WINDOWS.map((d) => (
                <option key={d} value={d}>
                  {windowWords(d)}
                </option>
              ))}
            </select>
            <span id="report-days-hint" className={`text-xs ${mutedClass}`}>
              Whole UTC days that end yesterday: a report made on Monday covers no part of Monday.
            </span>
            <FieldError id="report-days-error" message={err("days")} />
          </div>
          <div className="flex flex-col gap-1 text-sm">
            <label htmlFor="report-asset">Asset prefix (optional)</label>
            <input
              id="report-asset"
              maxLength={MAX_ASSET}
              placeholder="plant/"
              className={inputClass}
              value={form.asset}
              {...described("report-asset", "asset")}
              onChange={(e) => set("asset", e.target.value)}
            />
            <FieldError id="report-asset-error" message={err("asset")} />
          </div>
          <div className="flex flex-col gap-1 text-sm">
            <label htmlFor="report-source">Source (optional)</label>
            <select
              id="report-source"
              className={`${selectClass} min-h-11`}
              value={form.sourceId}
              {...described("report-source", "source_id")}
              onChange={(e) => set("sourceId", e.target.value)}
            >
              <option value="">All sources</option>
              {items.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
              {/* The report's source while the list loads, or when it no longer holds it. */}
              {form.sourceId && !items.some((s) => s.id === form.sourceId) && (
                <option value={form.sourceId}>{report?.source_id === form.sourceId && report.source_name ? report.source_name : "Unknown source"}</option>
              )}
            </select>
            <FieldError id="report-source-error" message={err("source_id")} />
            <ErrorLine error={sources.error} prefix="Could not load the sources" />
          </div>
        </div>
        <div className="space-y-2">
          <div role="group" aria-label="Schedule presets" className="flex flex-wrap gap-2">
            {REPORT_SCHEDULE_PRESETS.map((preset) => (
              <button
                key={preset.label}
                type="button"
                aria-pressed={schedule === preset.cron}
                className={`${buttonClass} min-h-9 px-3 py-1 aria-pressed:border-slate-900 aria-pressed:bg-slate-100 dark:aria-pressed:border-slate-100 dark:aria-pressed:bg-slate-800`}
                onClick={() => set("schedule", preset.cron)}
              >
                {preset.label}
              </button>
            ))}
          </div>
          <div className="flex flex-col gap-1 text-sm sm:max-w-sm">
            <label htmlFor="report-schedule">Schedule (cron, UTC, at most once a day)</label>
            <input
              id="report-schedule"
              className={`${inputClass} font-mono`}
              placeholder="0 6 * * 1"
              value={form.schedule}
              {...described("report-schedule", "schedule", "report-schedule-words")}
              onChange={(e) => set("schedule", e.target.value)}
            />
            <span id="report-schedule-words" className={`text-xs ${mutedClass}`}>
              {schedule ? describeCron(schedule) : "Only on request: the report is made when someone asks for it."}
            </span>
            <FieldError id="report-schedule-error" message={err("schedule")} />
          </div>
        </div>
        <div className="flex flex-col gap-1 text-sm sm:max-w-md">
          <label htmlFor="report-recipients">Recipients (one email address per line)</label>
          <textarea
            id="report-recipients"
            rows={4}
            className={`${inputClass} py-2 font-mono`}
            value={form.recipients}
            {...described("report-recipients", "recipients", "report-recipients-hint")}
            onChange={(e) => set("recipients", e.target.value)}
          />
          <span id="report-recipients-hint" className={`text-xs ${mutedClass}`}>
            Up to {MAX_RECIPIENTS}. Each issue made by the schedule is emailed to them with the PDF and the CSV; they need
            no account. Without recipients the issue is only stored.
          </span>
          <FieldError id="report-recipients-error" message={err("recipients")} />
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={form.enabled} onChange={(e) => set("enabled", e.target.checked)} />
          Enabled (a disabled report is not made by its schedule)
        </label>
      </div>
      {api.other && (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          Could not save the report: {api.other}
        </p>
      )}
      <button type="submit" className={buttonClass} disabled={pending}>
        {submitLabel}
      </button>
    </form>
  );
}
