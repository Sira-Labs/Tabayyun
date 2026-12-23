import { useMutation, useQueryClient, useQuery, type InfiniteData } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { buttonClass } from "../../components/Brand";
import {
  MAX_NOTE,
  acceptErrorText,
  acceptQuestion,
  changeSentence,
  countsSentence,
  dismissErrorText,
  effectSentence,
  hasValue,
  suggestionKeys,
  suggestionsApi,
  type ThresholdSuggestion,
} from "../../suggestions";
import type { Page } from "../../types";
import { dialogs, inputClass } from "../admin/ui";

/** What is said after a decision, for the page's status line. */
export function decisionNotice(done: ThresholdSuggestion): string {
  if (done.status !== "accepted") return `Dismissed the suggestion for ${done.check_id}.`;
  return `Accepted the suggestion for ${done.check_id}: the suite${done.suite ? ` "${done.suite.name}"` : ""} has a rule for this series. The next run uses it.`;
}

type LineProps = {
  suggestion: ThresholdSuggestion;
  canWrite: boolean;
  /** Where one list holds several series: the series' name, said in the buttons' names. */
  seriesLabel?: string;
  onDecided: (s: ThresholdSuggestion) => void;
};

/** One check with its counts and, where the job computed one, the value that would loosen it
 * and what that costs (spec 086). Editors get "Accept" (asked once more, with the suite named)
 * and "Dismiss", with an optional note for either. */
export function SuggestionLine({ suggestion: s, canWrite, seriesLabel, onDecided }: LineProps) {
  const queryClient = useQueryClient();
  const [note, setNote] = useState("");
  const without = (items: ThresholdSuggestion[]) => items.filter((item) => item.id !== s.id);
  const readAgain = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: suggestionKeys.open(s.series_id) }),
      queryClient.invalidateQueries({ queryKey: suggestionKeys.workspace }),
    ]);
  const decided = (done: ThresholdSuggestion) => {
    onDecided(done);
    // It leaves the lists at once, whatever the reads that follow do; the mutation stays
    // pending until those reads are over.
    queryClient.setQueryData<{ items: ThresholdSuggestion[] }>(suggestionKeys.open(s.series_id), (old) =>
      old ? { ...old, items: without(old.items) } : old,
    );
    queryClient.setQueryData<InfiniteData<Page<ThresholdSuggestion>>>(suggestionKeys.workspace, (old) =>
      old ? { ...old, pages: old.pages.map((page) => ({ ...page, items: without(page.items) })) } : old,
    );
    return readAgain();
  };
  // A refusal means the list is out of date.
  const refused = () => void readAgain();
  const body = () => note.trim() || null;
  const dismiss = useMutation({ mutationFn: () => suggestionsApi.dismiss(s.id, body()), onSuccess: decided, onError: refused });
  const accept = useMutation({ mutationFn: () => suggestionsApi.accept(s.id, body()), onSuccess: decided, onError: refused });
  const busy = dismiss.isPending || accept.isPending;
  const noteId = `suggestion-note-${s.id}`;
  const named = seriesLabel ? `${s.check_id} for ${seriesLabel}` : s.check_id;
  const withValue = hasValue(s) ? s : null;

  return (
    <li className="space-y-2 py-2">
      <p>
        <span className="font-mono text-xs font-semibold">{s.check_id}</span>
        <span className="block">{countsSentence(s.evidence)}</span>
        {withValue && (
          <span className="block" data-testid="suggested-change">
            {changeSentence(withValue)}
            {s.suite && (
              <>
                {" in the suite "}
                <Link to="/suites/$suiteId" params={{ suiteId: s.suite.id }} className="underline underline-offset-2">
                  {s.suite.name}
                </Link>
              </>
            )}
            {s.effect && `: it ${effectSentence(s.effect, s.evidence.window_days)}`}.
            {!s.suite && " The suite it was computed for was deleted, so it cannot be accepted."}
          </span>
        )}
      </p>
      {canWrite && (
        <div className="flex flex-wrap items-end gap-2">
          <label htmlFor={noteId} className="flex min-w-0 flex-1 flex-col gap-1">
            Note (optional)
            <input
              id={noteId}
              className={`${inputClass} w-full min-w-0`}
              maxLength={MAX_NOTE}
              value={note}
              onChange={(e) => {
                setNote(e.target.value);
                // A refusal is about what was sent; once the note is edited it is no longer said.
                dismiss.reset();
                accept.reset();
              }}
            />
          </label>
          {withValue && s.acceptable && (
            <button
              type="button"
              className={buttonClass}
              aria-label={`Accept ${named}`}
              disabled={busy}
              onClick={() => {
                dismiss.reset();
                if (dialogs.confirm(acceptQuestion(withValue))) accept.mutate();
              }}
            >
              {accept.isPending ? "Accepting…" : "Accept"}
            </button>
          )}
          <button
            type="button"
            className={buttonClass}
            aria-label={`Dismiss ${named}`}
            disabled={busy}
            onClick={() => {
              accept.reset();
              dismiss.mutate();
            }}
          >
            {dismiss.isPending ? "Dismissing…" : "Dismiss"}
          </button>
        </div>
      )}
      {dismiss.error && <p role="alert">Could not dismiss it: {dismissErrorText(dismiss.error)}</p>}
      {accept.error && <p role="alert">Could not accept it: {acceptErrorText(accept.error)}</p>}
    </li>
  );
}

/** The series' open threshold suggestions (spec 039, spec 086): checks that people marked as
 * false positives, or whose corrections they rejected, often enough, each with the value that
 * would loosen it where there is one. Nothing is shown when there are none; a failed read
 * shows nothing either, the notice is an aside to the page. */
export function Suggestions({ seriesId, canWrite }: { seriesId: string; canWrite: boolean }) {
  const open = useQuery({ queryKey: suggestionKeys.open(seriesId), queryFn: () => suggestionsApi.open(seriesId), staleTime: 30_000 });
  const [status, setStatus] = useState("");
  const items = open.data?.items ?? [];
  // The last decision is announced also when it emptied the list.
  const announce = (
    <p role="status" aria-live="polite" className="sr-only">
      {status}
    </p>
  );
  if (items.length === 0) return status ? announce : null;

  return (
    <section
      aria-labelledby="suggestions-heading"
      className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200"
    >
      <h2 id="suggestions-heading" className="text-base font-semibold">
        {items.length === 1 ? "A check may be too sensitive on this series" : "Checks may be too sensitive on this series"}
      </h2>
      <p>People marked its findings as false positives or rejected their corrections. Look at its threshold in the suite; nothing was changed.</p>
      <ul className="mt-1 divide-y divide-amber-300 dark:divide-amber-800">
        {items.map((s) => (
          <SuggestionLine key={s.id} suggestion={s} canWrite={canWrite} onDecided={(done) => setStatus(decisionNotice(done))} />
        ))}
      </ul>
      {announce}
    </section>
  );
}
