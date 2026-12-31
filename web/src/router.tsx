import { Outlet, createRootRoute, createRoute, createRouter, lazyRouteComponent, type RouterHistory } from "@tanstack/react-router";
import { setUnauthorizedHandler } from "./api";
import { validateCompareSearch } from "./compare/url";
import { validateInboxSearch } from "./findingsInbox";
import { validateOverviewSearch } from "./overview";
import { Account } from "./pages/Account";
import { ADMIN_TABS, Admin, type AdminTab } from "./pages/admin/Admin";
import { Layout } from "./pages/Layout";
import { Login } from "./pages/Login";
import { RunForm } from "./pages/RunForm";
import { RunReport } from "./pages/RunReport";
import { RunsList } from "./pages/RunsList";
import { SeriesCatalogue, validateSeriesSearch } from "./pages/SeriesCatalogue";
import { SeriesDetail } from "./pages/SeriesDetail";
import { validateSeriesPageSearch } from "./seriesChart";
import { validateIssueSearch } from "./shares";
import { SourceDetail } from "./pages/sources/SourceDetail";
import { SourceNew } from "./pages/sources/SourceNew";
import { SourcesList } from "./pages/sources/SourcesList";

/** Fallback for unknown paths. */
function NotFound() {
  return <p className="p-6">Page not found.</p>;
}

const rootRoute = createRootRoute({ component: Outlet, notFoundComponent: NotFound });

// Everything but /login lives under the signed-in layout, which checks the session.
const appRoute = createRoute({ getParentRoute: () => rootRoute, id: "_app", component: Layout });

// The overview (spec 032) loads on its first visit, like the alerts pages.
const indexRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/",
  validateSearch: validateOverviewSearch,
  component: lazyRouteComponent(() => import("./pages/overview/Overview"), "Overview"),
});
const runsRoute = createRoute({ getParentRoute: () => appRoute, path: "/runs", component: RunsList });
const newRunRoute = createRoute({ getParentRoute: () => appRoute, path: "/runs/new", component: RunForm });
const runRoute = createRoute({ getParentRoute: () => appRoute, path: "/runs/$runId", component: RunReport });
const seriesRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/series",
  validateSearch: validateSeriesSearch,
  component: SeriesCatalogue,
});
const seriesDetailRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/series/$seriesId",
  validateSearch: validateSeriesPageSearch,
  component: SeriesDetail,
});
// The compare view loads on its first visit, which keeps it out of the app's first chunk.
const compareRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/compare",
  validateSearch: validateCompareSearch,
  component: lazyRouteComponent(() => import("./pages/Compare"), "Compare"),
});
// The Explorer (spec 093) loads on its first visit too.
const explorerRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/explorer",
  component: lazyRouteComponent(() => import("./pages/Explorer"), "Explorer"),
});
const sourcesRoute = createRoute({ getParentRoute: () => appRoute, path: "/sources", component: SourcesList });
const newSourceRoute = createRoute({ getParentRoute: () => appRoute, path: "/sources/new", component: SourceNew });
const sourceRoute = createRoute({ getParentRoute: () => appRoute, path: "/sources/$sourceId", component: SourceDetail });
// The suites pages load on their first visit, like the compare view.
const suitesRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/suites",
  component: lazyRouteComponent(() => import("./pages/suites/SuitesList"), "SuitesList"),
});
const newSuiteRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/suites/new",
  component: lazyRouteComponent(() => import("./pages/suites/SuiteNew"), "SuiteNew"),
});
const suiteRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/suites/$suiteId",
  component: lazyRouteComponent(() => import("./pages/suites/SuiteDetail"), "SuiteDetail"),
});
const editSuiteRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/suites/$suiteId/edit",
  component: lazyRouteComponent(() => import("./pages/suites/SuiteEdit"), "SuiteEdit"),
});
// The asset types pages (spec 089) load on their first visit too.
const assetTypesRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/asset-types",
  component: lazyRouteComponent(() => import("./pages/assetTypes/AssetTypesList"), "AssetTypesList"),
});
const assetTypeRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/asset-types/$typeId",
  component: lazyRouteComponent(() => import("./pages/assetTypes/AssetTypeDetail"), "AssetTypeDetail"),
});
// The reports pages (spec 048) load on their first visit too.
const reportsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/reports",
  component: lazyRouteComponent(() => import("./pages/reports/ReportsList"), "ReportsList"),
});
const newReportRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/reports/new",
  component: lazyRouteComponent(() => import("./pages/reports/ReportNew"), "ReportNew"),
});
const reportRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/reports/$reportId",
  component: lazyRouteComponent(() => import("./pages/reports/ReportDetail"), "ReportDetail"),
});
const editReportRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/reports/$reportId/edit",
  component: lazyRouteComponent(() => import("./pages/reports/ReportEdit"), "ReportEdit"),
});
const reportIssueRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/reports/$reportId/issues/$issueId",
  component: lazyRouteComponent(() => import("./pages/reports/ReportIssue"), "ReportIssuePage"),
});
// The alerts pages load on their first visit too.
const alertsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/alerts",
  component: lazyRouteComponent(() => import("./pages/alerts/AlertsList"), "AlertsList"),
});
const newAlertRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/alerts/new",
  component: lazyRouteComponent(() => import("./pages/alerts/AlertNew"), "AlertNew"),
});
const alertRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/alerts/$alertId",
  component: lazyRouteComponent(() => import("./pages/alerts/AlertDetail"), "AlertDetail"),
});
const editAlertRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/alerts/$alertId/edit",
  component: lazyRouteComponent(() => import("./pages/alerts/AlertEdit"), "AlertEdit"),
});
// The findings inbox loads on its first visit too.
const findingsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/findings",
  validateSearch: validateInboxSearch,
  component: lazyRouteComponent(() => import("./pages/findings/FindingsInbox"), "FindingsInbox"),
});
// The workspace's open threshold suggestions (spec 086), linked from the inbox.
const suggestionsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/findings/suggestions",
  component: lazyRouteComponent(() => import("./pages/findings/Suggestions"), "WorkspaceSuggestions"),
});
const accountRoute = createRoute({ getParentRoute: () => appRoute, path: "/settings/account", component: Account });
const adminRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/admin",
  validateSearch: (search: Record<string, unknown>): { tab?: AdminTab } =>
    ADMIN_TABS.includes(search.tab as AdminTab) ? { tab: search.tab as AdminTab } : {},
  component: Admin,
});

// What was shared with the caller (spec 041): the list and the reader, inside the shell. They
// load on their first visit, and render for a member without any workspace.
const sharedRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/shared",
  component: lazyRouteComponent(() => import("./pages/share/Shared"), "SharedWithMe"),
});
const sharedReaderRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/shared/$shareId",
  // The chosen issue of a report share (spec 049).
  validateSearch: validateIssueSearch,
  component: lazyRouteComponent(() => import("./pages/share/Shared"), "SharedReader"),
});

const loginRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/login",
  validateSearch: (search: Record<string, unknown>): { next?: string } =>
    typeof search.next === "string" ? { next: search.next } : {},
  component: Login,
});

// The page of a share link (spec 041): outside the signed-in layout, as /login is. It asks
// for no session and shows no navigation; its 401 is a password form, not the login page.
const shareLinkRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/share/$token",
  validateSearch: validateIssueSearch,
  component: lazyRouteComponent(() => import("./pages/share/LinkPage"), "LinkPage"),
});

export const routeTree = rootRoute.addChildren([
  appRoute.addChildren([
    indexRoute,
    runsRoute,
    newRunRoute,
    runRoute,
    seriesRoute,
    seriesDetailRoute,
    compareRoute,
    explorerRoute,
    sourcesRoute,
    newSourceRoute,
    sourceRoute,
    suitesRoute,
    newSuiteRoute,
    suiteRoute,
    editSuiteRoute,
    assetTypesRoute,
    assetTypeRoute,
    alertsRoute,
    newAlertRoute,
    alertRoute,
    editAlertRoute,
    reportsRoute,
    newReportRoute,
    reportRoute,
    editReportRoute,
    reportIssueRoute,
    findingsRoute,
    suggestionsRoute,
    accountRoute,
    adminRoute,
    sharedRoute,
    sharedReaderRoute,
  ]),
  loginRoute,
  shareLinkRoute,
]);

/** The app router; tests pass a memory history. A 401 from any API call goes to /login with
 * the current path as `next`; never from the page of a share link, whose requests are
 * anonymous and whose address holds a token that must not travel on as `next`. */
export function makeRouter(history?: RouterHistory) {
  const router = createRouter({ routeTree, history, defaultPreload: "intent" });
  setUnauthorizedHandler(() => {
    const { pathname, href } = router.state.location;
    if (pathname !== "/login" && !pathname.startsWith("/share/")) void router.navigate({ to: "/login", search: { next: href } });
  });
  return router;
}

export const router = makeRouter();

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}
