// Threshold suggestions (spec 039, spec 086): the checks people contradicted often enough on a
// series, with the counts behind each, the value that would loosen the check where one can be
// computed, their dismissal, and accepting a value into its suite as a rule for the series.
import { ApiError, apiGet, apiSend } from "./api";
import type { Person } from "./corrections";
import type { Page } from "./types";

/** The counts behind a suggestion, as the job last made them. */
export type SuggestionEvidence = {
  window_days: number;
  false_positives: number;
  rejected_corrections: number;
  approved_corrections: number;
  last_signal_at: string | null;
};

export type SuggestionStatus = "open" | "dismissed" | "accepted";

/** What the suggested value would do to the series' findings of the check from the suite's
 * runs in the window: how many there are, how many it would not raise, how many of those a
 * person confirmed with an approved correction, and whether the value is the furthest a
 * suggestion may move (`capped`). */
export type SuggestionEffect = { findings: number; silenced: number; silenced_confirmed: number; capped: boolean };

/** A suggestion as the API returns it. `param`, the two values, `effect` and `suite` are null
 * where no value can be computed; `acceptable` says whether "Accept" would work now. */
export type ThresholdSuggestion = {
  id: string;
  series_id: string;
  series_name: string | null;
  check_id: string;
  direction: "loosen";
  status: SuggestionStatus;
  evidence: SuggestionEvidence;
  suite: { id: string; name: string } | null;
  param: string | null;
  current_value: unknown;
  suggested_value: unknown;
  effect: SuggestionEffect | null;
  acceptable: boolean;
  created_at: string;
  updated_at: string;
  decided_by: Person | null;
  decided_at: string | null;
  decision_note: string | null;
};

/** The longest note of a decision the API takes. */
export const MAX_NOTE = 500;
/** How many suggestions the workspace's page asks for at a time. */
export const PAGE_SIZE = 50;

const id = encodeURIComponent;

export const suggestionsApi = {
  /** The series' open suggestions, newest first. */
  open: (seriesId: string) => apiGet<{ items: ThresholdSuggestion[] }>(`/api/series/${id(seriesId)}/threshold-suggestions`),
  /** One page of the workspace's open suggestions, newest first. */
  workspace: (cursor?: string) =>
    apiGet<Page<ThresholdSuggestion>>(`/api/threshold-suggestions?status=open&limit=${PAGE_SIZE}${cursor ? `&cursor=${id(cursor)}` : ""}`),
  dismiss: (suggestionId: string, note: string | null) =>
    apiSend<ThresholdSuggestion>("POST", `/api/threshold-suggestions/${id(suggestionId)}/dismiss`, { note }),
  /** Write the suggested value into its suite as a rule for the one series. The request names
   * what the confirmation named, from the suggestion as it was shown: the suite, the
   * parameter and the two values. If the job has written another of them since, the API
   * answers `stale` and writes nothing. */
  accept: (s: ThresholdSuggestion & { param: string }, note: string | null) =>
    apiSend<ThresholdSuggestion>("POST", `/api/threshold-suggestions/${id(s.id)}/accept`, {
      suite_id: s.suite?.id ?? null,
      param: s.param,
      current_value: s.current_value,
      suggested_value: s.suggested_value,
      note,
    }),
};

/** Query keys; a series' list lives under the series' key, so a decision on the page reads
 * it again. */
export const suggestionKeys = {
  open: (seriesId: string) => ["series", seriesId, "threshold-suggestions"] as const,
  workspace: ["threshold-suggestions", "open"] as const,
};

const counted = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** The counts in a sentence, e.g. "3 false positives and 1 rejected correction in 90 days,
 * 0 approved corrections". */
export function countsSentence(e: SuggestionEvidence): string {
  const against = `${counted(e.false_positives, "false positive", "false positives")} and ${counted(e.rejected_corrections, "rejected correction", "rejected corrections")}`;
  return `${against} in ${counted(e.window_days, "day", "days")}, ${counted(e.approved_corrections, "approved correction", "approved corrections")}`;
}

/** A parameter's value as the suite's page writes it: text as it is, anything else as JSON. */
export function valueWords(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** Whether the suggestion says what to change. */
export function hasValue(s: ThresholdSuggestion): s is ThresholdSuggestion & { param: string } {
  return s.param !== null && s.suggested_value !== null && s.suggested_value !== undefined;
}

/** The change in a sentence, e.g. "Change t from 5 to 6.3 for this series". */
export function changeSentence(s: ThresholdSuggestion & { param: string }): string {
  return `Change ${s.param} from ${valueWords(s.current_value)} to ${valueWords(s.suggested_value)} for this series`;
}

/** The effect in a sentence, e.g. "silences 4 of its 9 findings of this check from the suite's
 * runs in the last 90 days, none of them confirmed by an approved correction". A capped value
 * says so: it is the furthest a suggestion moves, and some marked findings stay. */
export function effectSentence(effect: SuggestionEffect, windowDays: number): string {
  const of = `${effect.silenced} of its ${counted(effect.findings, "finding", "findings")} of this check from the suite's runs in the last ${counted(windowDays, "day", "days")}`;
  const confirmed =
    effect.silenced === 0
      ? ""
      : effect.silenced_confirmed === 0
        ? ", none of them confirmed by an approved correction"
        : `, ${effect.silenced_confirmed} of them confirmed by an approved correction`;
  const capped = effect.capped ? ". A suggestion moves a value no further than this: some findings marked as false positives would still be raised" : "";
  return `silences ${of}${confirmed}${capped}`;
}

/** What "Accept" asks before it changes the suite: the suite by name, the change, and that the
 * rule is for this series only. */
export function acceptQuestion(s: ThresholdSuggestion & { param: string }): string {
  const series = s.series_name ?? "this series";
  const suite = s.suite?.name ?? "";
  return `Add a rule to the suite "${suite}"? It sets ${s.param} of ${s.check_id} to ${valueWords(s.suggested_value)} for the series "${series}" only (now ${valueWords(s.current_value)}). Other series keep their value, and no finding changes until the suite runs again.`;
}

const DECISION_TEXT: Record<string, string> = {
  not_open: "This suggestion was already dismissed or accepted.",
  "not found": "It no longer exists, or you cannot see it.",
  no_value: "This suggestion has no value to accept.",
  suite_gone: "The suite it was computed for was deleted.",
  stale:
    "The suggestion or its suite changed since this page read it, so nothing was written. The list was read again: check the value and accept again. If it is refused once more, the suite changed and the suggestion is brought up to date within a day.",
  too_many_rules: "The check already has 50 rules in the suite, the most a suite keeps. Remove one in the suite first.",
  ambiguous_series: "A rule for this series would also apply to others: its external id holds * or ?, or another series of the dataset has it as its name. Add the rule in the suite by hand.",
  rule_refused: "The suite would not be valid with the new rule. Add the rule in the suite by hand to see what is wrong.",
};

function decisionErrorText(error: unknown, forbidden: string): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return forbidden;
    return DECISION_TEXT[error.message] ?? error.message;
  }
  return error instanceof Error ? error.message : String(error);
}

/** What a refused dismissal means, or the API's text. */
export function dismissErrorText(error: unknown): string {
  return decisionErrorText(error, "Only editors of the workspace dismiss suggestions.");
}

/** What a refused accept means, or the API's text. */
export function acceptErrorText(error: unknown): string {
  return decisionErrorText(error, "Only editors of the workspace accept suggestions.");
}

/** A refused decision, kept by the list it was made in: the suggestion's line may be gone by
 * the time it is read (somebody else decided it), so the words name the check and series. */
export type Refusal = { id: string; text: string };

/** The refusal of an accept or a dismissal in words, e.g. "Could not accept the suggestion for
 * tby.spikes on F-12: …"; `seriesLabel` is given where one list holds several series. */
export function refusalOf(what: "accept" | "dismiss", s: ThresholdSuggestion, error: unknown, seriesLabel?: string): Refusal {
  const about = seriesLabel ? `${s.check_id} on ${seriesLabel}` : s.check_id;
  const words = what === "accept" ? acceptErrorText(error) : dismissErrorText(error);
  return { id: s.id, text: `Could not ${what} the suggestion for ${about}: ${words}` };
}
