import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearch } from "@tanstack/react-router";
import { buttonClass } from "../../components/Brand";
import {
  doorKey,
  doorOf,
  doorRefusal,
  expiryWords,
  grantDoor,
  resourceWords,
  scopeText,
  sharedHeading,
  sharesApi,
  sharesKeys,
  type SharedWithMe as Grant,
} from "../../shares";
import { ErrorLine, panelClass } from "../admin/ui";
import { DeadShare, ShareBanner, ShareBody, useShareTitle } from "./Reader";

const mutedClass = "text-slate-600 dark:text-slate-400";
const linkClass = "font-medium text-sky-800 underline underline-offset-2 dark:text-sky-300";

/** How a grant reached the caller. */
function viaWords(grant: Grant): string {
  return grant.via === "team" ? `through the team ${grant.team ?? "you are in"}` : "to you";
}

/** `/shared` (spec 041): what was shared with the caller, directly or through a team. Each
 * entry opens the reader; none of it needs a role in the share's workspace. */
export function SharedWithMe() {
  const grants = useQuery({ queryKey: sharesKeys.withMe, queryFn: sharesApi.sharedWithMe });
  const items = grants.data?.items ?? [];
  return (
    <section aria-labelledby="shared-heading" className="space-y-4">
      <h1 id="shared-heading" className="text-lg font-semibold">
        Shared with me
      </h1>
      <p className={`text-sm ${mutedClass}`}>
        Single series, findings lists, overviews and reports that an admin of a workspace shared with you or with a team you are in. They are
        read-only.
      </p>
      {grants.isPending && <p>Loading…</p>}
      <ErrorLine error={grants.error} prefix="Could not load what is shared with you" />
      {grants.isSuccess && items.length === 0 && <p>Nothing has been shared with you yet.</p>}
      {items.length > 0 && (
        <ul aria-label="Shared with me" className="space-y-3">
          {items.map((grant) => (
            <li key={grant.id} className={`${panelClass} space-y-1`}>
              <Link to="/shared/$shareId" params={{ shareId: grant.id }} className={`${linkClass} [overflow-wrap:anywhere]`}>
                {resourceWords(grant.resource_type, grant.resource_name)}
              </Link>
              <p className="text-sm [overflow-wrap:anywhere]">{scopeText(grant.resource_type, grant.scope)}</p>
              <p className={`text-sm ${mutedClass}`}>
                From workspace <span className="[overflow-wrap:anywhere]">{grant.workspace}</span> · shared {viaWords(grant)} · {expiryWords(grant.expires_at)}
              </p>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/** `/shared/$shareId`: one grant, read through its door inside the signed-in shell. A share
 * that is not the caller's, has ended or is a link's shows the one refusal page. */
export function SharedReader() {
  const { shareId } = useParams({ from: "/_app/shared/$shareId" });
  return <GrantReader key={shareId} shareId={shareId} />;
}

function GrantReader({ shareId }: { shareId: string }) {
  const base = grantDoor(shareId);
  const summary = useQuery({ queryKey: ["share", doorKey(base), "summary"], queryFn: () => doorOf(base).summary(), retry: false });
  const data = summary.data;
  useShareTitle(data ? sharedHeading(data.resource_type, data.resource_name) : null);
  // The chosen issue of a report share is in the URL.
  const { issue } = useSearch({ from: "/_app/shared/$shareId" });
  const navigate = useNavigate({ from: "/shared/$shareId" });
  const refusal = summary.error ? doorRefusal(summary.error) : null;
  return (
    <div className="space-y-4">
      <p className="text-sm">
        <Link to="/shared" className="text-sky-800 underline underline-offset-2 dark:text-sky-300">
          Shared with me
        </Link>
      </p>
      {summary.isPending && <p className={mutedClass}>Opening…</p>}
      {refusal && (refusal.kind === "dead" || refusal.kind === "password") && <DeadShare />}
      {refusal && (refusal.kind === "error" || refusal.kind === "limited") && (
        <div className="space-y-2">
          <ErrorLine error={summary.error} prefix="Could not open the share" />
          <button type="button" className={buttonClass} onClick={() => void summary.refetch()}>
            Try again
          </button>
        </div>
      )}
      {data && !refusal && (
        <>
          <ShareBanner summary={data} />
          <ShareBody base={base} password={null} summary={data} issue={issue} onIssue={(id) => void navigate({ search: { issue: id } })} />
        </>
      )}
    </div>
  );
}
