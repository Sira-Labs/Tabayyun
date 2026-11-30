import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { buttonClass } from "../../components/Brand";
import { MAX_NOTE, countsSentence, dismissErrorText, suggestionKeys, suggestionsApi, type ThresholdSuggestion } from "../../suggestions";
import { inputClass } from "../admin/ui";

type LineProps = { suggestion: ThresholdSuggestion; canWrite: boolean; onDismissed: (s: ThresholdSuggestion) => void };

/** One check with its counts and, for editors, "Dismiss" with an optional note. */
function SuggestionLine({ suggestion: s, canWrite, onDismissed }: LineProps) {
  const queryClient = useQueryClient();
  const [note, setNote] = useState("");
  const dismiss = useMutation({
    mutationFn: () => suggestionsApi.dismiss(s.id, note.trim() || null),
    onSuccess: (done) => {
      onDismissed(done);
      // It leaves the list at once, whatever the read that follows does; the mutation stays
      // pending until that read is over.
      queryClient.setQueryData<{ items: ThresholdSuggestion[] }>(suggestionKeys.open(s.series_id), (old) =>
        old ? { ...old, items: old.items.filter((item) => item.id !== done.id) } : old,
      );
      return queryClient.invalidateQueries({ queryKey: suggestionKeys.open(s.series_id) });
    },
    // A refusal means the list is out of date.
    onError: () => void queryClient.invalidateQueries({ queryKey: suggestionKeys.open(s.series_id) }),
  });
  const noteId = `suggestion-note-${s.id}`;

  return (
    <li className="space-y-2 py-2">
      <p>
        <span className="font-mono text-xs font-semibold">{s.check_id}</span>
        <span className="block">{countsSentence(s.evidence)}</span>
      </p>
      {canWrite && (
        <div className="flex flex-wrap items-end gap-2">
          <label htmlFor={noteId} className="flex min-w-0 flex-1 flex-col gap-1">
            Note (optional)
            <input id={noteId} className={`${inputClass} w-full min-w-0`} maxLength={MAX_NOTE} value={note} onChange={(e) => setNote(e.target.value)} />
          </label>
          <button type="button" className={buttonClass} aria-label={`Dismiss ${s.check_id}`} disabled={dismiss.isPending} onClick={() => dismiss.mutate()}>
            {dismiss.isPending ? "Dismissing…" : "Dismiss"}
          </button>
        </div>
      )}
      {dismiss.error && <p role="alert">Could not dismiss it: {dismissErrorText(dismiss.error)}</p>}
    </li>
  );
}

/** The series' open threshold suggestions (spec 039): checks that people marked as false
 * positives, or whose corrections they rejected, often enough. Nothing is shown when there
 * are none; a failed read shows nothing either, the notice is an aside to the page. */
export function Suggestions({ seriesId, canWrite }: { seriesId: string; canWrite: boolean }) {
  const open = useQuery({ queryKey: suggestionKeys.open(seriesId), queryFn: () => suggestionsApi.open(seriesId), staleTime: 30_000 });
  const [status, setStatus] = useState("");
  const items = open.data?.items ?? [];
  // The last dismissal is announced also when it emptied the list.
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
          <SuggestionLine key={s.id} suggestion={s} canWrite={canWrite} onDismissed={(done) => setStatus(`Dismissed the suggestion for ${done.check_id}.`)} />
        ))}
      </ul>
      {announce}
    </section>
  );
}
