import { useQuery } from "@tanstack/react-query";
import { Link, getRouteApi } from "@tanstack/react-router";
import { ORG_ADMIN_ROLES, adminApi, adminErrorText, isPasskeyRequired, type OrgRole } from "../../admin";
import { authApi } from "../../auth";
import { AccessReview } from "./AccessReview";
import { ApiTokens } from "./ApiTokens";
import { Audit } from "./Audit";
import { Embeds } from "./Embeds";
import { Licence } from "./Licence";
import { Members } from "./Members";
import { PasskeyGate } from "./PasskeyGate";
import { PublishTargets } from "./PublishTargets";
import { Shares } from "./Shares";
import { Teams } from "./Teams";
import { Workspaces } from "./Workspaces";

export type AdminTab = "members" | "workspaces" | "teams" | "publish" | "shares" | "tokens" | "embeds" | "review" | "licence" | "audit";
export const ADMIN_TABS: AdminTab[] = ["members", "workspaces", "teams", "publish", "shares", "tokens", "embeds", "review", "licence", "audit"];
const TAB_LABELS: Record<AdminTab, string> = {
  members: "Members",
  workspaces: "Workspaces",
  teams: "Teams",
  publish: "Publish targets",
  shares: "Shares",
  tokens: "API tokens",
  embeds: "Embeds",
  review: "Access review",
  licence: "Licence",
  audit: "Audit log",
};

const route = getRouteApi("/_app/admin");

const tabClass = "rounded px-3 py-2 text-sm font-medium hover:bg-slate-200 dark:hover:bg-slate-800";
const tabActive = "bg-slate-200 text-slate-900 dark:bg-slate-800 dark:text-white";

/** `/admin` (spec 014): members and invitations, workspaces and their access, teams, and the
 * audit log; the current workspace's publish targets (spec 038), shares (spec 041), API
 * tokens (spec 087) and embed keys (spec 088); the access review of the org (spec 094) and
 * the install's licence (spec 095), for org admins alone. Org admins see every tab; workspace admins see
 * their workspaces, the publish targets, the shares, the API tokens, the embeds and the log.
 * A missing passkey sign-in shows the gate instead. */
export function Admin() {
  const { tab } = route.useSearch();
  const me = useQuery({ queryKey: ["me"], queryFn: authApi.me, retry: false, staleTime: 60_000 });
  const role = me.data?.role as OrgRole | undefined;
  const isOrgAdmin = role !== undefined && ORG_ADMIN_ROLES.has(role);
  // One cheap call first: it answers `second-factor-required` before any tab renders.
  const probe = useQuery({
    queryKey: ["admin", "probe", isOrgAdmin],
    queryFn: async (): Promise<unknown> => (isOrgAdmin ? adminApi.org() : adminApi.workspaces()),
    enabled: me.isSuccess,
    retry: false,
  });
  const tabs = isOrgAdmin ? ADMIN_TABS : (["workspaces", "publish", "shares", "tokens", "embeds", "audit"] as AdminTab[]);
  const current = tabs.includes(tab ?? "members") ? (tab ?? tabs[0]) : tabs[0];

  return (
    <section aria-labelledby="admin-heading" className="space-y-4">
      <h1 id="admin-heading" className="text-lg font-semibold">
        Admin
      </h1>
      {(me.isPending || probe.isPending) && <p>Loading…</p>}
      {probe.isError && isPasskeyRequired(probe.error) && <PasskeyGate />}
      {probe.isError && !isPasskeyRequired(probe.error) && (
        <p role="alert" className="text-red-700 dark:text-red-400">
          {adminErrorText(probe.error)}
        </p>
      )}
      {probe.isSuccess && role && (
        <>
          <nav aria-label="Admin sections" className="flex flex-wrap gap-1">
            {tabs.map((t) => (
              <Link
                key={t}
                to="/admin"
                search={{ tab: t }}
                className={`${tabClass} ${t === current ? tabActive : ""}`}
                aria-current={t === current ? "page" : undefined}
              >
                {TAB_LABELS[t]}
              </Link>
            ))}
          </nav>
          {current === "members" && <Members myRole={role} />}
          {current === "workspaces" && <Workspaces isOrgAdmin={isOrgAdmin} isOwner={role === "owner"} />}
          {current === "teams" && <Teams />}
          {current === "publish" && <PublishTargets />}
          {current === "shares" && <Shares />}
          {current === "tokens" && <ApiTokens />}
          {current === "embeds" && <Embeds />}
          {current === "review" && <AccessReview />}
          {current === "licence" && <Licence />}
          {current === "audit" && <Audit isOrgAdmin={isOrgAdmin} />}
        </>
      )}
    </section>
  );
}
