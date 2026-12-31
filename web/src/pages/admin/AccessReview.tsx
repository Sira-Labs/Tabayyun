import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { ATTESTATION_NOTE_MAX, adminApi, personLabel, type Attestation } from "../../admin";
import { buttonClass } from "../../components/Brand";
import { saveFile } from "../../download";
import { formatLocalTime } from "../../format";
import { ErrorLine, inputClass, panelClass } from "./ui";

/** The export downloaded in this browser session: what a sign-off names. Kept in the query
 * cache, so it outlives a change of tab and is gone with the page. */
type Downloaded = { sha256: string; name: string; at: string };
const DOWNLOADED_KEY = ["admin", "access-review", "downloaded"];
const ATTESTATIONS_KEY = ["admin", "access-review", "attestations"];

/** A hash as a list shows it: its first twelve characters. */
export const shortHash = (sha256: string): string => sha256.slice(0, 12);

/** Access review tab (spec 094): download who holds which access as CSV, record that it was
 * reviewed, and see the past sign-offs. A sign-off names the hash of the export downloaded
 * here, so there is none before a download. */
export function AccessReview() {
  const client = useQueryClient();
  const downloaded = useQuery<Downloaded | null>({
    queryKey: DOWNLOADED_KEY,
    queryFn: () => null,
    staleTime: Infinity,
    gcTime: Infinity,
  }).data;
  const attestations = useQuery({ queryKey: ATTESTATIONS_KEY, queryFn: adminApi.attestations });
  const [note, setNote] = useState("");
  const [recorded, setRecorded] = useState<Attestation | null>(null);

  const download = useMutation({
    mutationFn: adminApi.accessReviewCsv,
    onSuccess: ({ blob, name, sha256 }) => {
      saveFile(name, blob);
      client.setQueryData<Downloaded>(DOWNLOADED_KEY, { sha256, name, at: new Date().toISOString() });
      setRecorded(null);
    },
  });
  const attest = useMutation({
    mutationFn: (sha256: string) => adminApi.attest(sha256, note.trim()),
    onSuccess: (made) => {
      setRecorded(made);
      setNote("");
      void client.invalidateQueries({ queryKey: ATTESTATIONS_KEY });
    },
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (downloaded) attest.mutate(downloaded.sha256);
  };
  const items = attestations.data ?? [];

  return (
    <section aria-labelledby="access-review-heading" className="space-y-4">
      <h2 id="access-review-heading" className="font-semibold">
        Access review
      </h2>
      <div className={`${panelClass} space-y-3`}>
        <p className="text-sm text-slate-700 dark:text-slate-300">
          The export lists everyone and everything with access to this organisation: members, their roles in each workspace (directly,
          through a team or through their organisation role), teams, service accounts, API tokens, embed keys, open invitations and live
          shares. It holds no token, key or password. Each download is recorded in the audit log.
        </p>
        <button type="button" className={buttonClass} disabled={download.isPending} onClick={() => download.mutate()}>
          {download.isPending ? "Preparing…" : "Download CSV"}
        </button>
        <ErrorLine error={download.error} prefix="Could not download the access list" />
        {downloaded && (
          <p role="status" className="text-sm">
            Downloaded <span className="font-medium">{downloaded.name}</span> at {formatLocalTime(downloaded.at)}. SHA-256:{" "}
            <code className="break-all font-mono text-xs">{downloaded.sha256}</code>
          </p>
        )}
      </div>

      <form onSubmit={submit} aria-labelledby="record-review-heading" className={`${panelClass} space-y-3`}>
        <h3 id="record-review-heading" className="font-medium">
          Record review
        </h3>
        <p id="record-review-hint" className="text-sm text-slate-700 dark:text-slate-300">
          {downloaded
            ? `Signs off the export ${shortHash(downloaded.sha256)}… that you downloaded here. Say what you checked and what you changed.`
            : "Download the CSV first: a sign-off names the export that was reviewed."}
        </p>
        <label className="block text-sm font-medium" htmlFor="review-note">
          Note
        </label>
        <textarea
          id="review-note"
          aria-describedby="record-review-hint"
          className={`${inputClass} w-full py-2`}
          rows={3}
          maxLength={ATTESTATION_NOTE_MAX}
          disabled={attest.isPending}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
        <button type="submit" className={buttonClass} disabled={!downloaded || attest.isPending}>
          Record review
        </button>
        <ErrorLine error={attest.error} prefix="Could not record the review" />
        {recorded && (
          <p role="status" className="text-sm text-green-800 dark:text-green-300">
            Review recorded at {formatLocalTime(recorded.created_at)} for export {shortHash(recorded.sha256)}….
          </p>
        )}
      </form>

      <section aria-labelledby="sign-offs-heading" className="space-y-2">
        <h3 id="sign-offs-heading" className="font-medium">
          Past sign-offs
        </h3>
        <ErrorLine error={attestations.error} prefix="Could not load the sign-offs" />
        {attestations.isSuccess && items.length === 0 && <p className="text-slate-600 dark:text-slate-400">No review has been recorded yet.</p>}
        {items.length > 0 && (
          <div role="region" aria-label="Sign-offs, newest first" tabIndex={0} className="overflow-x-auto rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
            <table className="w-full text-left text-sm">
              <caption className="sr-only">Sign-offs, newest first</caption>
              <thead className="bg-slate-100 text-xs uppercase tracking-wide text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                <tr>
                  <th scope="col" className="p-2">When</th>
                  <th scope="col" className="p-2">Who</th>
                  <th scope="col" className="p-2">Note</th>
                  <th scope="col" className="p-2">Export</th>
                </tr>
              </thead>
              <tbody>
                {items.map((a) => (
                  <tr key={a.id} className="border-t border-slate-200 align-top dark:border-slate-800">
                    <td className="whitespace-nowrap p-2">{formatLocalTime(a.created_at)}</td>
                    <td className="p-2">{a.actor ? personLabel(a.actor) : "removed user"}</td>
                    <td className="whitespace-pre-wrap p-2">{a.note || "—"}</td>
                    <td className="p-2">
                      <code className="font-mono text-xs" title={a.sha256}>
                        {shortHash(a.sha256)}…
                      </code>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </section>
  );
}
