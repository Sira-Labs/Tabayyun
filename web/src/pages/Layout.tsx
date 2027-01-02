import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, Outlet, useRouter, useRouterState } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import { ORG_ADMIN_ROLES } from "../admin";
import { ApiError, api, apiGet } from "../api";
import { authApi, signOut } from "../auth";
import { Brand, buttonClass } from "../components/Brand";
import { LicenceBanner } from "../components/Licence";
import { WorkspacePicker } from "../components/WorkspacePicker";
import { useIsPhone } from "../hooks/useIsPhone";
import { useLiveEvents } from "../hooks/useLiveEvents";
import { refusalOf, type LicenceRefusal } from "../licence";
import { PwaNotices } from "../pwa/Notices";
import { currentWorkspaceId, resolveWorkspace, setWorkspaceId } from "../workspace";
import { BottomBar, MENU_ID, Menu } from "./MobileNav";
import { NoAccess } from "./NoAccess";

type Version = { version: string; env: string };

const navClass =
  "rounded px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-200 dark:text-slate-300 dark:hover:bg-slate-800";
const navActive = "bg-slate-200 text-slate-900 dark:bg-slate-800 dark:text-white";

/** The email a 403 `no_access` answer names, if any. */
function noAccessEmail(error: unknown): string | null | undefined {
  if (!(error instanceof ApiError) || error.status !== 403) return undefined;
  const body = error.body as { detail?: unknown; email?: unknown } | null;
  if (body?.detail !== "no_access") return undefined;
  return typeof body.email === "string" ? body.email : null;
}

/** Why an invitation was not accepted, when a 403 `no_access` answer says the licence has
 * no seat free (spec 095); null otherwise. */
function noSeat(error: unknown): LicenceRefusal | null {
  if (!(error instanceof ApiError) || error.status !== 403) return null;
  return refusalOf((error.body as { licence?: unknown } | null)?.licence);
}

/** Holds the workspace's live event stream (spec 030) for as long as the frame shows it. */
function LiveEvents({ workspaceId }: { workspaceId: string | null }) {
  useLiveEvents(workspaceId);
  return null;
}

/** Page frame of the signed-in app: checks the session (spec 013) and picks the workspace
 * (spec 014), then the header with navigation, the workspace, the user and sign-out, the
 * route, and the API status. Below `md` (spec 045) the row of links gives way to a `Menu`
 * button and a bottom bar. Under the header, the licence's warning when there is one (spec
 * 095). A 401 goes to /login (the API client's handler); a user without
 * access sees "No access yet", a member without a workspace "No workspace yet" (but the
 * admin panel and "Shared with me", which need none). */
export function Layout() {
  const me = useQuery({ queryKey: ["me"], queryFn: authApi.me, retry: false, staleTime: 60_000 });
  const workspaces = useQuery({
    queryKey: ["workspaces"],
    queryFn: api.listWorkspaces,
    enabled: me.isSuccess,
    staleTime: 60_000,
  });
  const version = useQuery({ queryKey: ["version"], queryFn: () => apiGet<Version>("/api/version") });
  const [signOutError, setSignOutError] = useState<string | null>(null);
  // The admin panel and what was shared with the caller (spec 041) need no workspace.
  const needsNoWorkspace = useRouterState({
    select: (state) => /^\/(admin|shared)(\/|$)/.test(state.location.pathname),
  });

  const phone = useIsPhone();
  const [menuWanted, setMenuWanted] = useState(false);
  // Leaving the phone layout closes the menu for good: it must not come back by itself when
  // the window is narrow again (state adjusted while rendering, not in an effect).
  if (!phone && menuWanted) setMenuWanted(false);
  const menuOpen = phone && menuWanted;
  // The button the menu was opened with, to give focus back to: Safari does not focus a
  // button that is clicked, so `document.activeElement` would not name it.
  const opener = useRef<HTMLElement | null>(null);
  const openMenu = (from: HTMLElement) => {
    opener.current = from;
    setMenuWanted(true);
  };
  // Any navigation closes the menu, also one that was not a choice in it (back, a redirect).
  const router = useRouter();
  useEffect(() => router.subscribe("onBeforeNavigate", () => setMenuWanted(false)), [router]);

  const denied = noAccessEmail(me.error);
  if (denied !== undefined) return <NoAccess email={denied} licence={noSeat(me.error)} />;
  // The first check only: once it has failed (offline, spec 045), a page that asks for the
  // session again must not put this in the page's place, which would unmount the page, end
  // its request and start over.
  const checking = me.isPending && !me.isFetched;
  if (checking || (me.error instanceof ApiError && me.error.status === 401) || (me.isSuccess && workspaces.isPending)) {
    return (
      <>
        <PwaNotices />
        <p className="p-6 text-slate-600">Checking your session…</p>
      </>
    );
  }
  const current = workspaces.data ? resolveWorkspace(workspaces.data, currentWorkspaceId()) : null;
  // Requests read the module's choice, so it must be settled before the route renders; a stored
  // id that is no longer visible is replaced here (idempotent, not React state).
  if (current && current.id !== currentWorkspaceId()) setWorkspaceId(current.id);
  const isAdmin =
    (me.data && ORG_ADMIN_ROLES.has(me.data.role)) || (workspaces.data ?? []).some((w) => w.role === "admin");
  const doSignOut = () => void signOut().catch((e: Error) => setSignOutError(e.message));
  const canSignOut = !!me.data && me.data.sign_in_method !== "dev";

  return (
    <div
      className={`min-h-dvh bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100 ${
        phone ? "pb-[calc(3.5rem+1px+env(safe-area-inset-bottom))]" : ""
      }`}
    >
      <a href="#main" className="sr-only focus:not-sr-only focus:absolute focus:left-4 focus:top-4 focus:rounded focus:bg-white focus:px-3 focus:py-2 dark:focus:bg-slate-900">
        Skip to content
      </a>
      <header className="border-b border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
        {phone ? (
          <div className="mx-auto flex max-w-5xl items-center justify-between gap-3 px-4 py-2">
            <Link to="/" className="flex min-h-11 items-center">
              <Brand compact />
            </Link>
            <button
              type="button"
              className={`${navClass} min-h-11 border border-slate-300 dark:border-slate-700`}
              aria-expanded={menuOpen}
              aria-controls={MENU_ID}
              onClick={(e) => openMenu(e.currentTarget)}
            >
              Menu
            </button>
          </div>
        ) : (
        <div className="mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-3 px-4 py-3">
          <Link to="/">
            <Brand />
          </Link>
          <nav aria-label="Main" className="flex flex-wrap items-center gap-1">
            <Link to="/" activeOptions={{ exact: true, includeSearch: false }} className={navClass} activeProps={{ className: navActive }}>
              Overview
            </Link>
            <Link to="/runs" activeOptions={{ exact: true }} className={navClass} activeProps={{ className: navActive }}>
              Runs
            </Link>
            <Link to="/runs/new" className={navClass} activeProps={{ className: navActive }}>
              New run
            </Link>
            <Link to="/findings" className={navClass} activeProps={{ className: navActive }}>
              Findings
            </Link>
            <Link to="/series" className={navClass} activeProps={{ className: navActive }}>
              Series
            </Link>
            <Link to="/compare" className={navClass} activeProps={{ className: navActive }}>
              Compare
            </Link>
            <Link to="/explorer" className={navClass} activeProps={{ className: navActive }}>
              Explorer
            </Link>
            <Link to="/sources" className={navClass} activeProps={{ className: navActive }}>
              Sources
            </Link>
            <Link to="/suites" className={navClass} activeProps={{ className: navActive }}>
              Suites
            </Link>
            <Link to="/asset-types" className={navClass} activeProps={{ className: navActive }}>
              Asset types
            </Link>
            <Link to="/alerts" className={navClass} activeProps={{ className: navActive }}>
              Alerts
            </Link>
            <Link to="/reports" className={navClass} activeProps={{ className: navActive }}>
              Reports
            </Link>
            <Link to="/shared" className={navClass} activeProps={{ className: navActive }}>
              Shared with me
            </Link>
            {isAdmin && (
              <Link to="/admin" className={navClass} activeProps={{ className: navActive }}>
                Admin
              </Link>
            )}
            <Link to="/settings/account" className={navClass} activeProps={{ className: navActive }}>
              Account
            </Link>
            {me.data && me.data.sign_in_method !== "dev" && (
              <button type="button" className={navClass} onClick={doSignOut}>
                Sign out <span className="sr-only">{me.data.user.display_name}</span>
              </button>
            )}
          </nav>
        </div>
        )}
        {me.data && (
          <div className="mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-2 px-4 pb-2 text-xs text-slate-600 dark:text-slate-400">
            <span>
              {me.data.user.display_name} · {me.data.org.name}
            </span>
            {current && workspaces.data && <WorkspacePicker workspaces={workspaces.data} current={current} />}
          </div>
        )}
      </header>
      <LicenceBanner enabled={me.isSuccess} />
      <PwaNotices />
      <main id="main" className="mx-auto max-w-5xl space-y-6 px-4 py-6">
        {me.isError && (
          <p role="alert" className="text-red-700 dark:text-red-400">
            Could not check your session: {me.error.message}
          </p>
        )}
        {signOutError && (
          <p role="alert" className="text-red-700 dark:text-red-400">
            Could not sign out: {signOutError}
          </p>
        )}
        {workspaces.isError && (
          <p role="alert" className="text-red-700 dark:text-red-400">
            Could not load your workspaces: {workspaces.error.message}
          </p>
        )}
        <LiveEvents workspaceId={current?.id ?? null} />
        {workspaces.isSuccess && !current && !needsNoWorkspace ? <NoWorkspace isAdmin={!!isAdmin} /> : <Outlet />}
      </main>
      <footer className="mx-auto max-w-5xl px-4 pb-6 text-xs text-slate-600 dark:text-slate-400">
        {version.isPending && "Connecting to API…"}
        {version.isError && <span className="text-red-700 dark:text-red-400">API unreachable: {version.error.message}</span>}
        {version.data && `API ${version.data.version} · ${version.data.env}`}
      </footer>
      {phone && <BottomBar menuOpen={menuOpen} onMore={openMenu} />}
      {menuOpen && (
        <Menu
          isAdmin={!!isAdmin}
          who={me.data ? `${me.data.user.display_name} · ${me.data.org.name}` : null}
          returnTo={opener}
          onClose={() => setMenuWanted(false)}
          onSignOut={canSignOut ? doSignOut : undefined}
          signOutName={me.data?.user.display_name}
        />
      )}
    </div>
  );
}

/** A member of the org without a role in any workspace yet. Org admins still reach the admin
 * panel to create one. */
function NoWorkspace({ isAdmin }: { isAdmin: boolean }) {
  const client = useQueryClient();
  return (
    <section aria-labelledby="no-workspace-heading" className="space-y-2">
      <h1 id="no-workspace-heading" className="text-lg font-semibold">
        No workspace yet
      </h1>
      <p>
        You are a member of the organisation, but no workspace has been shared with you yet. Ask an admin to give you
        access to one, then check again.
      </p>
      <button type="button" className={buttonClass} onClick={() => void client.invalidateQueries({ queryKey: ["workspaces"] })}>
        Check again
      </button>
      {isAdmin && (
        <p>
          <Link to="/admin" search={{ tab: "workspaces" }} className="underline">
            Create a workspace
          </Link>
        </p>
      )}
    </section>
  );
}
