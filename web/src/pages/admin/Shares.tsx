import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { api } from "../../api";
import { buttonClass } from "../../components/Brand";
import { formatLocalTime, formatNumber } from "../../format";
import { resourceWords, revokeQuestion, scopeText, shareFailure, sharesApi, sharesKeys, stateWords, subjectWords, type Share, type StateFilter } from "../../shares";
import { currentWorkspaceId, resolveWorkspace } from "../../workspace";
import { dangerButtonClass, dialogs, panelClass, selectClass } from "./ui";

const mutedClass = "text-slate-600 dark:text-slate-400";
const STATES: { value: StateFilter; label: string }[] = [
  { value: "active", label: "Active" },
  { value: "ended", label: "Ended" },
  { value: "all", label: "All" },
];
const cell = "p-2 align-top";

/** A link's views and its last one; a grant's reads are not counted. */
function viewsWords(share: Share): string {
  if (share.subject.type !== "link") return "—";
  const count = `${formatNumber(share.view_count)} ${share.view_count === 1 ? "view" : "views"}`;
  return share.last_viewed_at ? `${count}, last ${formatLocalTime(share.last_viewed_at)}` : count;
}

const expires = (share: Share) => (share.expires_at ? formatLocalTime(share.expires_at) : "never");

/** The admin area's "Shares" (spec 041): what the current workspace shares, with whom, and
 * "Revoke". A link's address is not here: it was shown once, when the link was made. */
export function Shares() {
  const filterId = useId();
  const queryClient = useQueryClient();
  const [state, setState] = useState<StateFilter>("active");
  const [done, setDone] = useState("");
  const workspaces = useQuery({ queryKey: ["workspaces"], queryFn: api.listWorkspaces, staleTime: 60_000 });
  const workspace = workspaces.data ? resolveWorkspace(workspaces.data, currentWorkspaceId()) : null;
  const shares = useInfiniteQuery({
    queryKey: [...sharesKeys.all, "inventory", state],
    queryFn: ({ pageParam }) => sharesApi.list({ state, cursor: pageParam }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next,
  });
  const items = shares.data?.pages.flatMap((p) => p.items) ?? [];
  const revoke = useMutation({
    mutationFn: (share: Share) => sharesApi.revoke(share.id),
    onMutate: () => setDone(""),
    onSuccess: (_none, share) => {
      setDone(share.subject.type === "link" ? "The link was revoked." : `No longer shared with ${share.subject.name ?? "them"}.`);
      void queryClient.invalidateQueries({ queryKey: sharesKeys.all });
    },
  });
  const ask = (share: Share) => {
    if (dialogs.confirm(revokeQuestion(share))) revoke.mutate(share);
  };
  const revokeButton = (share: Share) =>
    share.state === "active" && (
      <button
        type="button"
        className={dangerButtonClass}
        disabled={revoke.isPending}
        aria-label={`Revoke: ${resourceWords(share.resource_type, share.resource_name)}, ${subjectWords(share)}`}
        onClick={() => ask(share)}
      >
        Revoke
      </button>
    );
  const what = (share: Share) => (
    <>
      <span className="font-medium break-words">{resourceWords(share.resource_type, share.resource_name)}</span>
      {share.label && <span className={`block text-xs break-words ${mutedClass}`}>{share.label}</span>}
    </>
  );

  return (
    <section aria-labelledby="shares-heading" className={`${panelClass} space-y-3`}>
      <div className="flex flex-wrap items-end justify-between gap-2">
        <h2 id="shares-heading" className="font-semibold">
          Shares{workspace ? ` of ${workspace.name}` : ""}
        </h2>
        <div className="flex flex-col gap-1 text-sm">
          <label htmlFor={filterId}>Show</label>
          <select id={filterId} className={selectClass} value={state} onChange={(e) => setState(e.target.value as StateFilter)}>
            {STATES.map((s) => (
              <option key={s.value} value={s.value}>
                {s.label}
              </option>
            ))}
          </select>
        </div>
      </div>
      <p className={`text-sm ${mutedClass}`}>
        Single series, findings lists, overviews and reports of this workspace that are shared with people, teams or by link. A link&apos;s address was shown
        once, when it was made, and is not kept: revoke a link that went astray and make a new one.
      </p>
      {shares.error ? (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          Could not load the shares: {shareFailure(shares.error)}
        </p>
      ) : null}
      {shares.isPending ? (
        <p className={`text-sm ${mutedClass}`}>Loading…</p>
      ) : items.length === 0 && !shares.error ? (
        <p className={`text-sm ${mutedClass}`}>{state === "active" ? "Nothing is shared at the moment." : "No shares here."}</p>
      ) : (
        <>
          <table aria-label="Shares" className="hidden w-full text-left text-sm sm:table">
            <thead className="border-b border-slate-200 text-xs uppercase tracking-wide text-slate-600 dark:border-slate-800 dark:text-slate-400">
              <tr>
                <th scope="col" className={cell}>What</th>
                <th scope="col" className={cell}>To</th>
                <th scope="col" className={cell}>Shows</th>
                <th scope="col" className={cell}>Expires</th>
                <th scope="col" className={cell}>Views</th>
                <th scope="col" className={cell}>Created by</th>
                <th scope="col" className={cell}>State</th>
                <th scope="col" className={cell}>
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {items.map((share) => (
                <tr key={share.id} className="border-b border-slate-100 last:border-0 dark:border-slate-800">
                  <td className={cell}>{what(share)}</td>
                  <td className={`${cell} break-words`}>{subjectWords(share)}</td>
                  <td className={`${cell} break-words`}>{scopeText(share.resource_type, share.scope)}</td>
                  <td className={`${cell} text-xs`}>{expires(share)}</td>
                  <td className={`${cell} text-xs`}>{viewsWords(share)}</td>
                  <td className={`${cell} break-words`}>{share.created_by?.name ?? "—"}</td>
                  <td className={cell}>{stateWords(share.state, share.resource_type)}</td>
                  <td className={cell}>{revokeButton(share)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {/* Below 640 px the same rows as cards. */}
          <ul aria-label="Shares" className="divide-y divide-slate-200 text-sm sm:hidden dark:divide-slate-800">
            {items.map((share) => (
              <li key={share.id} className="space-y-1 py-3">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">{what(share)}</div>
                  {revokeButton(share)}
                </div>
                <p className="[overflow-wrap:anywhere]">
                  {subjectWords(share)} · {stateWords(share.state, share.resource_type)}
                </p>
                <p className="[overflow-wrap:anywhere]">{scopeText(share.resource_type, share.scope)}</p>
                <p className={`text-xs ${mutedClass}`}>
                  Expires {expires(share)}
                  {share.subject.type === "link" ? ` · ${viewsWords(share)}` : ""} · by {share.created_by?.name ?? "—"}
                </p>
              </li>
            ))}
          </ul>
        </>
      )}
      {shares.hasNextPage && (
        <button type="button" className={buttonClass} disabled={shares.isFetchingNextPage} onClick={() => void shares.fetchNextPage()}>
          {shares.isFetchingNextPage ? "Loading…" : "Show more"}
        </button>
      )}
      {revoke.error ? (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          Could not revoke: {shareFailure(revoke.error)}
        </p>
      ) : null}
      <p role="status" aria-live="polite" className={done ? "text-sm" : "sr-only"}>
        {done}
      </p>
    </section>
  );
}
