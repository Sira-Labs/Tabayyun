// Publish targets, publications and downloads of a series (spec 038, ADR-0019): the API's
// shapes, its calls and the words for its codes. A publication is a record per target and
// attempt; a correction has no "published" status.
import { ApiError, apiBlob, apiGet, apiSend } from "./api";
import type { Person } from "./corrections";
import { fileNameOf } from "./download";
import { searchOfLayer, searchOfRange, type Layer, type Range } from "./seriesChart";

export type TargetType = "parquet" | "sql_table";
export type PublishTarget = {
  id: string;
  name: string;
  type: TargetType;
  config: { folder?: string };
  enabled: boolean;
  created_at: string;
  updated_at: string;
};
export type TargetBody = { name: string; type: TargetType; config: { folder?: string }; enabled?: boolean };

export type PublicationStatus = "queued" | "published" | "failed";
export type Publication = {
  id: string;
  series_id: string;
  target: { id: string; name: string; type: TargetType };
  correction_id: string | null;
  version: number | null;
  status: PublicationStatus;
  rows: number | null;
  location: string | null;
  error: string | null;
  requested_by: Person | null;
  created_at: string;
  finished_at: string | null;
};

export type ExportFormat = "parquet" | "csv";
export const EXPORT_FORMATS: readonly { format: ExportFormat; label: string }[] = [
  { format: "parquet", label: "Parquet" },
  { format: "csv", label: "CSV" },
];

const id = encodeURIComponent;

/** The download of a range of a layer; a raw request names no layer, as the chart's. */
export function exportUrl(seriesId: string, range: Range, layer: Layer, format: ExportFormat): string {
  const q = new URLSearchParams({ ...searchOfRange(range), ...searchOfLayer(layer), format });
  return `/api/series/${id(seriesId)}/export?${q.toString()}`;
}

export const publishingApi = {
  targets: () => apiGet<{ items: PublishTarget[] }>("/api/publish-targets"),
  createTarget: (body: TargetBody) => apiSend<PublishTarget>("POST", "/api/publish-targets", body),
  updateTarget: (targetId: string, body: Partial<Pick<TargetBody, "name" | "config" | "enabled">>) =>
    apiSend<PublishTarget>("PATCH", `/api/publish-targets/${id(targetId)}`, body),
  deleteTarget: (targetId: string) => apiSend<void>("DELETE", `/api/publish-targets/${id(targetId)}`),
  /** The series' last publications, newest first. */
  publications: (seriesId: string, limit = 10) => apiGet<{ items: Publication[] }>(`/api/series/${id(seriesId)}/publications?limit=${limit}`),
  publish: (seriesId: string, targetId: string) => apiSend<Publication>("POST", `/api/series/${id(seriesId)}/publish`, { target_id: targetId }),
  /** The file of a range of a layer, with the name the server gives it. */
  download: async (seriesId: string, range: Range, layer: Layer, format: ExportFormat): Promise<{ blob: Blob; name: string }> => {
    const { blob, headers } = await apiBlob(exportUrl(seriesId, range, layer, format));
    return { blob, name: fileNameOf(headers, `series.${format}`) };
  },
};

/** Query keys; the publications live under the series' key, so an approval reads them again. */
export const publishingKeys = {
  targets: ["publish-targets"] as const,
  publications: (seriesId: string) => ["series", seriesId, "publications"] as const,
};

/** How often the publications are read while one is queued, and for how long after an
 * approval the page looks for the publications its job makes; tests shorten it. */
export const publicationPolling = { intervalMs: 2000, timeoutMs: 60_000 };

/** An approval whose publications the page is looking for. */
export type AwaitedPublication = { correctionId: string; since: number };

/** Whether the list should be read again soon: a publication is queued, or an approval's
 * publications have not appeared yet (they are made by a job) while a target could take them. */
export function shouldPoll(
  items: readonly Publication[] | undefined,
  waiting: AwaitedPublication | null,
  enabledTargets: number,
  now: number = Date.now(),
): boolean {
  if (items?.some((p) => p.status === "queued")) return true;
  if (!waiting || enabledTargets === 0 || now - waiting.since >= publicationPolling.timeoutMs) return false;
  return !items?.some((p) => p.correction_id === waiting.correctionId);
}

export const TARGET_TYPE_WORDS: Record<TargetType, string> = {
  parquet: "Parquet files in a folder",
  sql_table: "Table in Tabayyun's database",
};

/** Where a target writes, in words. */
export function targetPlace(target: Pick<PublishTarget, "type" | "config">): string {
  return target.type === "parquet" ? `Folder ${target.config.folder ?? ""}` : "Table published_samples";
}

/** The codes of a failed publication and of the refused requests, in words. */
export const PUBLISH_ERROR_TEXT: Record<string, string> = {
  too_large: "The series has more rows than a publication may write.",
  no_data: "There is no data to publish.",
  cache_unavailable: "The data store could not be read. Try again later.",
  write_failed: "The target could not be written. An administrator finds the reason in the server log.",
  not_corrected: "The series has no approved correction, so there is no corrected layer to publish.",
  target_disabled: "The target is disabled.",
  invalid_folder: "Use one to four folder names of letters, digits, '.', '_' and '-', separated by '/'.",
  invalid_name: "Names are 1 to 100 characters.",
  invalid_config: "A table target has no settings.",
  unknown_type: "That target type is not known.",
  name_taken: "Another target of this workspace has that name.",
  folder_taken: "Another target already writes to this folder.",
  "not found": "It no longer exists, or you cannot see it.",
  "not allowed to manage": "Only admins of the workspace change its publish targets.",
  "not allowed to write": "Only editors of the workspace publish a series.",
};

const DOWNLOAD_ERROR_TEXT: Record<string, string> = {
  window_too_large: "This range holds too many rows to download. Zoom in or pick a shorter range.",
  no_data: "There is no data in this range.",
  cache_unavailable: "The data store could not be read. Try again later.",
};

function errorText(error: unknown, words: Record<string, string>): string {
  if (error instanceof ApiError) return words[error.message] ?? error.message;
  return error instanceof Error ? error.message : String(error);
}

/** A user-facing message for a failed call about targets or publications. */
export const publishErrorText = (error: unknown): string => errorText(error, PUBLISH_ERROR_TEXT);
/** A user-facing message for a failed download. */
export const downloadErrorText = (error: unknown): string => errorText(error, DOWNLOAD_ERROR_TEXT);

/** A failed publication's code in words; an unknown code stays as it is. */
export function failureWords(code: string | null): string {
  return code ? (PUBLISH_ERROR_TEXT[code] ?? code) : "It failed.";
}

/** What a finished publication says in one sentence, e.g. "Published to Billing export, version 3." */
export function outcomeSentence(p: Publication): string {
  if (p.status === "published") return `Published to ${p.target.name}, version ${p.version}.`;
  if (p.status === "failed") return `Publishing to ${p.target.name} failed: ${failureWords(p.error)}`;
  return `Publishing to ${p.target.name} is queued.`;
}
