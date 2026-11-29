import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";
import { buttonClass } from "../../components/Brand";
import { saveFile } from "../../download";
import { formatLocalTime, formatNumber } from "../../format";
import {
  EXPORT_FORMATS,
  downloadErrorText,
  exportUrl,
  failureWords,
  outcomeSentence,
  publicationPolling,
  publishErrorText,
  publishingApi,
  publishingKeys,
  shouldPoll,
  type AwaitedPublication,
  type ExportFormat,
  type Publication,
  type PublicationStatus,
} from "../../publishing";
import type { Layer, Range } from "../../seriesChart";
import { ErrorLine, selectClass } from "../admin/ui";

const mutedClass = "text-slate-600 dark:text-slate-400";

const itemClass =
  "block w-full min-h-11 px-4 py-2 text-left text-sm hover:bg-slate-100 focus-visible:bg-slate-100 focus-visible:outline-none dark:hover:bg-slate-800 dark:focus-visible:bg-slate-800";

type DownloadProps = { seriesId: string; layer: Layer; range: Range | null };

/** "Download": the layer and range the chart shows, as a Parquet or a CSV file (spec 038). */
export function DownloadMenu({ seriesId, layer, range }: DownloadProps) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const box = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const menuId = useId();

  useEffect(() => {
    if (!open) return;
    box.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
    const outside = (e: MouseEvent) => {
      if (!box.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", outside);
    return () => document.removeEventListener("mousedown", outside);
  }, [open]);

  const close = (focus = true) => {
    setOpen(false);
    if (focus) button.current?.focus();
  };
  // The link's own request cannot name the workspace, so the click fetches the file with the
  // app's headers; the href stays for "copy link".
  const download = (e: React.MouseEvent, format: ExportFormat) => {
    e.preventDefault();
    if (!range) return;
    close();
    setError(null);
    setBusy(true);
    publishingApi
      .download(seriesId, range, layer, format)
      .then(
        ({ blob, name }) => saveFile(name, blob),
        (failed: unknown) => setError(failed),
      )
      .finally(() => setBusy(false));
  };
  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Escape") {
      e.stopPropagation();
      close();
      return;
    }
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    e.preventDefault();
    const items = [...(box.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? [])];
    const at = items.indexOf(document.activeElement as HTMLElement);
    items[(at + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length]?.focus();
  };

  return (
    <div ref={box} className="relative" onKeyDown={onKeyDown}>
      <button
        ref={button}
        type="button"
        className={buttonClass}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        disabled={!range || busy}
        title={layer === "raw" ? "The raw layer, in the range the chart shows" : "The corrected layer, in the range the chart shows"}
        onClick={() => setOpen((v) => !v)}
      >
        {busy ? "Downloading…" : "Download"}
      </button>
      {open && range && (
        <div
          id={menuId}
          role="menu"
          aria-label="Download as"
          className="absolute left-0 z-20 mt-1 min-w-36 sm:left-auto sm:right-0 overflow-hidden rounded border border-slate-300 bg-white shadow-lg dark:border-slate-700 dark:bg-slate-900"
        >
          {EXPORT_FORMATS.map(({ format, label }) => (
            <a key={format} role="menuitem" href={exportUrl(seriesId, range, layer, format)} download className={itemClass} onClick={(e) => download(e, format)}>
              {label}
            </a>
          ))}
        </div>
      )}
      {error !== null && (
        <p role="alert" className="absolute left-0 z-10 mt-1 w-64 sm:left-auto sm:right-0 max-w-[80vw] rounded border border-amber-300 bg-amber-50 p-2 text-sm text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200">
          Could not download it: {downloadErrorText(error)}{" "}
          <button type="button" className="underline" onClick={() => setError(null)}>
            Dismiss
          </button>
        </p>
      )}
    </div>
  );
}

const STATUS_CLASS: Record<PublicationStatus, string> = {
  queued: "bg-slate-200 text-slate-900 dark:bg-slate-700 dark:text-slate-100",
  published: "bg-emerald-700 text-white",
  failed: "bg-red-700 text-white",
};

/** One publication: target, version, rows, when, state, and a failure in words. */
function PublicationLine({ publication: p }: { publication: Publication }) {
  return (
    <li className="flex flex-col gap-0.5 px-2 py-2 text-sm">
      <span className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{p.target.name}</span>
        <span className={`rounded px-2 py-0.5 text-xs font-medium ${STATUS_CLASS[p.status] ?? ""}`}>{p.status}</span>
        {p.version !== null && <span>version {p.version}</span>}
        {p.rows !== null && <span>{formatNumber(p.rows)} rows</span>}
      </span>
      <span className={`text-xs ${mutedClass}`}>
        {formatLocalTime(p.finished_at ?? p.created_at)}
        {p.correction_id ? " · after an approval" : ` · by hand${p.requested_by?.name ? `, ${p.requested_by.name}` : ""}`}
        {p.location && p.status === "published" ? <span className="[overflow-wrap:anywhere]"> · {p.location}</span> : null}
      </span>
      {p.status === "queued" && <span className={mutedClass}>Waiting to be written…</span>}
      {p.status === "failed" && <span className="text-red-700 dark:text-red-400">Failed: {failureWords(p.error)}</span>}
    </li>
  );
}

type PublishedProps = {
  seriesId: string;
  /** Editors publish by hand; everybody reads the list. */
  canWrite: boolean;
  /** Whether the series has an approved correction: only then is there a layer to publish. */
  hasCorrected: boolean;
  /** An approval made on this page: its publications are made by a job and looked for. */
  waiting: AwaitedPublication | null;
};

/** "Published": the series' last publications and, for editors, "Publish now" (spec 038). */
export function Published({ seriesId, canWrite, hasCorrected, waiting }: PublishedProps) {
  const queryClient = useQueryClient();
  const targets = useQuery({ queryKey: publishingKeys.targets, queryFn: publishingApi.targets, staleTime: 30_000 });
  const enabled = (targets.data?.items ?? []).filter((t) => t.enabled);
  const publications = useQuery({
    queryKey: publishingKeys.publications(seriesId),
    queryFn: () => publishingApi.publications(seriesId),
    refetchInterval: (q) => (shouldPoll(q.state.data?.items, waiting, enabled.length) ? publicationPolling.intervalMs : false),
  });
  const [chosen, setChosen] = useState("");
  const [status, setStatus] = useState("");
  const targetId = enabled.some((t) => t.id === chosen) ? chosen : (enabled[0]?.id ?? "");
  const publish = useMutation({
    mutationFn: () => publishingApi.publish(seriesId, targetId),
    onMutate: () => setStatus(""),
    onSuccess: (made) => {
      setStatus(outcomeSentence(made));
      void queryClient.invalidateQueries({ queryKey: publishingKeys.publications(seriesId) });
    },
    // A refusal means the targets or the corrections are out of date.
    onError: () => void queryClient.invalidateQueries({ queryKey: publishingKeys.targets }),
  });
  const items = publications.data?.items ?? [];
  const selectId = useId();
  const canPublish = canWrite && hasCorrected && enabled.length > 0;

  return (
    <div className="space-y-2 border-t border-slate-200 pt-3 dark:border-slate-800">
      <h3 id="published-heading" className="text-sm font-semibold">
        Published
      </h3>
      <ErrorLine error={publications.error} prefix="Could not load the publications" />
      {publications.isPending ? (
        <p className={`text-sm ${mutedClass}`}>Loading…</p>
      ) : items.length === 0 && !publications.error ? (
        <p className={`text-sm ${mutedClass}`}>
          {targets.data && targets.data.items.length === 0
            ? "This workspace has no publish target. An admin adds one under Admin, Publish targets."
            : "Not published yet. Every approval publishes the corrected layer to the workspace's enabled targets."}
        </p>
      ) : (
        <ul aria-labelledby="published-heading" className="divide-y divide-slate-200 dark:divide-slate-800">
          {items.map((p) => (
            <PublicationLine key={p.id} publication={p} />
          ))}
        </ul>
      )}
      {canPublish && (
        <div className="flex flex-wrap items-end gap-2">
          <div className="flex min-w-0 flex-col gap-1 text-sm">
            <label htmlFor={selectId}>Target</label>
            <select id={selectId} className={`${selectClass} min-h-11 min-w-0`} value={targetId} onChange={(e) => setChosen(e.target.value)}>
              {enabled.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name}
                </option>
              ))}
            </select>
          </div>
          <button type="button" className={buttonClass} disabled={publish.isPending || !targetId} onClick={() => publish.mutate()}>
            {publish.isPending ? "Publishing…" : "Publish now"}
          </button>
        </div>
      )}
      <p role="status" aria-live="polite" className={status ? "text-sm" : "sr-only"}>
        {status}
      </p>
      {publish.error && (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          Could not publish it: {publishErrorText(publish.error)}
        </p>
      )}
    </div>
  );
}
