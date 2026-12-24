import { useMutation, useQueryClient, useQuery, type InfiniteData } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { buttonClass } from "../../components/Brand";
import {
  MAX_NOTE,
  acceptQuestion,
  changeSentence,
  countsSentence,
  effectSentence,
  hasValue,
  refusalOf,
  suggestionKeys,
  suggestionsApi,
  type Refusal,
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
  /** A refused decision. The list keeps and shows it: this line may leave the list with the
   * read that follows (somebody else decided the suggestion), and its own state with it. */
  onRefused: (refusal: Refusal) => void;
  /** The note was edited: a refusal about this suggestion is no longer said. */
  onEdited: (id: string) => void;
};

/** The decisions' outcome a list shows: the last refusal, until a decision succeeds or the
 * note of its suggestion is edited, and the last success for the status line. */
export function useDecisions() {
  const [status, setStatus] = useState("");
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  return {
    status,
    refusal,
    line: {
      onDecided: (done: ThresholdSuggestion) => {
        setRefusal(null);
        setStatus(decisionNotice(done));
      },
      onRefused: (refused: Refusal) => {
        setStatus("");
        setRefusal(refused);
      },
      onEdited: (id: string) => setRefusal((kept) => (kept?.id === id ? null : kept)),
    },
  };
}

/** One check with its counts and, where the job computed one, the value that would loosen it
 * and what that costs (spec 086). Editors get "Accept" (asked once more, with the suite named)
 * and "Dismiss", with an optional note for either. */
export function SuggestionLine({ suggestion: s, canWrite, seriesLabel, onDecided, onRefused, onEdited }: LineProps) {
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
  // A refusal means the list is out of date. It is handed to the list before the read: the
  // read may take this line away.
  const refused = (what: "accept" | "dismiss") => (error: unknown) => {
    onRefused(refusalOf(what, s, error, seriesLabel));
    void readAgain();
  };
  const body = () => note.trim() || null;
  const dismiss = useMutation({ mutationFn: () => suggestionsApi.dismiss(s.id, body()), onSuccess: decided, onError: refused("dismiss") });
  const withValue = hasValue(s) ? s : null;
  // What is sent is the suggestion as this line shows it, the one the confirmation named.
  // "Accept" is offered only for a suggestion with a value.
  const accept = useMutation({
    mutationFn: () => (withValue ? suggestionsApi.accept(withValue, body()) : Promise.reject(new Error("no_value"))),
    onSuccess: decided,
    onError: refused("accept"),
  });
  const busy = dismiss.isPending || accept.isPending;
  const noteId = `suggestion-note-${s.id}`;
  const named = seriesLabel ? `${s.check_id} for ${seriesLabel}` : s.check_id;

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
              // Not while a decision is on its way: the note is part of what was sent.
              disabled={busy}
              onChange={(e) => {
                setNote(e.target.value);
                onEdited(s.id);
              }}
            />
          </label>
          {withValue && s.acceptable && (
            <button
              type="button"
              className={buttonClass}
              aria-label={`Accept ${named}`}
              disabled={busy}
              onClick={() => dialogs.confirm(acceptQuestion(withValue)) && accept.mutate()}
            >
              {accept.isPending ? "Accepting…" : "Accept"}
            </button>
          )}
          <button
            type="button"
            className={buttonClass}
            aria-label={`Dismiss ${named}`}
            disabled={busy}
            onClick={() => dismiss.mutate()}
          >
            {dismiss.isPending ? "Dismissing…" : "Dismiss"}
          </button>
        </div>
      )}
    </li>
  );
}

/** The series' open threshold suggestions (spec 039, spec 086): checks that people marked as
 * false positives, or whose corrections they rejected, often enough, each with the value that
 * would loosen it where there is one. Nothing is shown when there are none; a failed read
 * shows nothing either, the notice is an aside to the page. */
export function Suggestions({ seriesId, canWrite }: { seriesId: string; canWrite: boolean }) {
  const open = useQuery({ queryKey: suggestionKeys.open(seriesId), queryFn: () => suggestionsApi.open(seriesId), staleTime: 30_000 });
  const decisions = useDecisions();
  const items = open.data?.items ?? [];
  // The last decision is announced, and the last refusal said, also when the list is empty:
  // a suggestion somebody else decided is gone when its refusal arrives.
  const announce = (
    <p role="status" aria-live="polite" className="sr-only">
      {decisions.status}
    </p>
  );
  const refusal = decisions.refusal && (
    <p role="alert" className="text-sm">
      {decisions.refusal.text}
    </p>
  );
  if (items.length === 0) {
    return decisions.status || refusal ? (
      <>
        {refusal}
        {announce}
      </>
    ) : null;
  }

  return (
    <section
      aria-labelledby="suggestions-heading"
      className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-200"
    >
      <h2 id="suggestions-heading" className="text-base font-semibold">
        {items.length === 1 ? "A check may be too sensitive on this series" : "Checks may be too sensitive on this series"}
      </h2>
      <p>People marked its findings as false positives or rejected their corrections. Look at its threshold in the suite; nothing was changed.</p>
      {refusal}
      <ul className="mt-1 divide-y divide-amber-300 dark:divide-amber-800">
        {items.map((s) => (
          <SuggestionLine key={s.id} suggestion={s} canWrite={canWrite} {...decisions.line} />
        ))}
      </ul>
      {announce}
    </section>
  );
}
