// Threshold suggestions of a series (spec 039): the checks people contradicted often enough
// on it, with the counts behind each, and their dismissal. The job that writes them computes
// no new value yet; the page says what it noticed.
import { ApiError, apiGet, apiSend } from "./api";
import type { Person } from "./corrections";

/** The counts behind a suggestion, as the job last made them. */
export type SuggestionEvidence = {
  window_days: number;
  false_positives: number;
  rejected_corrections: number;
  approved_corrections: number;
  last_signal_at: string | null;
};

export type SuggestionStatus = "open" | "dismissed";

/** A suggestion as the API returns it; the parameter and its values come with a later spec. */
export type ThresholdSuggestion = {
  id: string;
  series_id: string;
  check_id: string;
  direction: "loosen";
  status: SuggestionStatus;
  evidence: SuggestionEvidence;
  param: string | null;
  current_value: unknown;
  suggested_value: unknown;
  created_at: string;
  updated_at: string;
  decided_by: Person | null;
  decided_at: string | null;
  decision_note: string | null;
};

/** The longest note of a dismissal the API takes. */
export const MAX_NOTE = 500;

const id = encodeURIComponent;

export const suggestionsApi = {
  /** The series' open suggestions, newest first. */
  open: (seriesId: string) => apiGet<{ items: ThresholdSuggestion[] }>(`/api/series/${id(seriesId)}/threshold-suggestions`),
  dismiss: (suggestionId: string, note: string | null) =>
    apiSend<ThresholdSuggestion>("POST", `/api/threshold-suggestions/${id(suggestionId)}/dismiss`, { note }),
};

/** Query keys; the list lives under the series' key, so a decision on the page reads it again. */
export const suggestionKeys = {
  open: (seriesId: string) => ["series", seriesId, "threshold-suggestions"] as const,
};

const counted = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** The counts in a sentence, e.g. "3 false positives and 1 rejected correction in 90 days,
 * 0 approved corrections". */
export function countsSentence(e: SuggestionEvidence): string {
  const against = `${counted(e.false_positives, "false positive", "false positives")} and ${counted(e.rejected_corrections, "rejected correction", "rejected corrections")}`;
  return `${against} in ${counted(e.window_days, "day", "days")}, ${counted(e.approved_corrections, "approved correction", "approved corrections")}`;
}

const DISMISS_TEXT: Record<string, string> = {
  not_open: "This suggestion was already dismissed.",
  "not found": "It no longer exists, or you cannot see it.",
};

/** What a refused dismissal means, or the API's text. */
export function dismissErrorText(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return "Only editors of the workspace dismiss suggestions.";
    return DISMISS_TEXT[error.message] ?? error.message;
  }
  return error instanceof Error ? error.message : String(error);
}
