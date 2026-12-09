// Checks the installed-app side of spec 045 in Chromium, against the production build:
//
//   cd web && pnpm build && pnpm preview        (serves dist on :4173, /api proxied to :8000)
//   node web/scripts/pwa-check.mjs [base URL]   (default http://localhost:4173)
//
// It checks the manifest and its icons, Chromium's installability verdict, that the service
// worker controls the page and holds the shell only, that no API response ever comes from the
// worker, that an offline reload renders the shell under the offline notice, and that at
// 390 px no page of the spec's Behaviour 1 scrolls sideways. The page checks need a session
// and data: run them against a local API in dev sign-in mode (TABAYYUN_AUTH_MODE=dev) filled
// by deploy/examples/seed.py, with a suite and an alert rule besides. Without a session, with
// a list the script cannot read, with data missing or with a page that does not show its
// content, the script fails and says which. Not in CI, which has no browser. Uses the Playwright installed on the machine, which
// is not a dependency of the web app. Exit code 0 when every check passed.
import { createRequire } from "node:module";

// `require` finds a globally installed Playwright (NODE_PATH); `import` would not.
const { chromium } = createRequire(import.meta.url)("playwright");

const BASE = (process.argv[2] ?? "http://localhost:4173").replace(/\/$/, "");
const PHONE = { viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true };
const WIDTH = PHONE.viewport.width;
const OFFLINE = "You are offline. Tabayyun shows data only with a connection.";
const MANIFEST_MEMBERS = ["id", "name", "short_name", "description", "lang", "categories", "start_url", "scope", "display", "background_color", "theme_color", "icons", "shortcuts"];

let failed = 0;
function report(ok, name, detail = "") {
  if (!ok) failed += 1;
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? `  (${detail})` : ""}`);
}
const skip = (name, why) => {
  failed += 1;
  console.log(`SKIP  ${name}  (${why})`);
};

/** The app has rendered something in its root: the shell is up. */
const shellUp = (page) => page.waitForFunction(() => (document.getElementById("root")?.childElementCount ?? 0) > 0, null, { timeout: 15_000 });

/** Wait until `page` shows what the page at hand is expected to show: its heading, the
 * content named by `ready`, no "Loading…" left, and no error state (an alert other than `says`). Returns null when it
 * does, else why not: an error or loading screen must not be measured as if it were the
 * page. (The live event stream keeps a request open, so the network never goes idle.) */
async function ready(page, { heading, ready: selector, says }) {
  const main = page.locator("main");
  try {
    await main.locator("h1").filter({ hasText: heading }).first().waitFor({ state: "visible", timeout: 15_000 });
  } catch {
    const found = await main.locator("h1").allTextContents().catch(() => []);
    return `no heading ${heading}; h1: ${found.join(" | ") || "none"}`;
  }
  try {
    await main.locator(selector).first().waitFor({ state: "visible", timeout: 15_000 });
  } catch {
    const alerts = await main.locator("[role=alert]").allTextContents().catch(() => []);
    return `expected content did not appear (${selector})${alerts.length ? `; the page says: ${alerts.join(" | ")}` : ""}`;
  }
  // A loading indicator is an element whose whole text is one ("Loading runs…"); the word in
  // a name the page shows ("Loading bay alarm") is not.
  const loading = () =>
    [...document.querySelectorAll("main *")].some((node) => /^(Loading[^…]*…|Checking your session…|Opening…)$/.test(node.textContent?.trim() ?? ""));
  const stillLoading = await page.waitForFunction(`!(${loading})()`, null, { timeout: 10_000 }).then(() => false, () => true);
  if (stillLoading) return "still loading after 10 s";
  await page.waitForTimeout(400);
  // `says`: what the page says in an alert when nothing is wrong (compare, with no series chosen).
  const alerts = (await main.locator("[role=alert]").allTextContents()).filter((text) => !says?.test(text));
  return alerts.length ? `the page shows an error: ${alerts.join(" | ")}` : null;
}

const browser = await chromium.launch();
try {
  // ---- manifest and icons -------------------------------------------------------------
  const context = await browser.newContext(PHONE);
  const page = await context.newPage();
  const apiResponses = [];
  page.on("response", (response) => {
    const { pathname } = new URL(response.url());
    if (pathname.startsWith("/api/") || pathname === "/healthz") apiResponses.push(response);
  });

  const manifestResponse = await context.request.get(`${BASE}/manifest.webmanifest`);
  const manifest = manifestResponse.ok() ? await manifestResponse.json() : {};
  report(manifestResponse.ok(), "manifest is served", `${manifestResponse.status()} ${manifestResponse.headers()["content-type"] ?? ""}`);
  const missing = MANIFEST_MEMBERS.filter((member) => manifest[member] === undefined);
  report(missing.length === 0, "manifest has its members", missing.length ? `missing: ${missing.join(", ")}` : MANIFEST_MEMBERS.join(", "));
  report(manifest.id === "/" && manifest.scope === "/" && manifest.start_url === "/" && manifest.display === "standalone", "manifest id, scope, start_url, display", `${manifest.id} ${manifest.scope} ${manifest.start_url} ${manifest.display}`);
  const icons = manifest.icons ?? [];
  const has = (size, purpose) => icons.some((icon) => icon.sizes === size && (icon.purpose ?? "any").split(" ").includes(purpose));
  report(has("192x192", "any") && has("512x512", "any") && has("512x512", "maskable"), "manifest icons: 192 and 512 any, 512 maskable");
  const shortcuts = (manifest.shortcuts ?? []).map((shortcut) => `${shortcut.name} ${shortcut.url}`);
  report(shortcuts.includes("Findings /findings") && shortcuts.includes("New run /runs/new"), "manifest shortcuts", shortcuts.join("; "));

  await page.goto(`${BASE}/login`);
  await shellUp(page);
  const images = [...icons, ...(manifest.shortcuts ?? []).flatMap((shortcut) => shortcut.icons ?? [])];
  const sizes = await page.evaluate(
    (list) =>
      Promise.all(
        list.map(
          (icon) =>
            new Promise((resolve) => {
              const image = new Image();
              image.onload = () => resolve(`${image.naturalWidth}x${image.naturalHeight}`);
              image.onerror = () => resolve("failed");
              image.src = icon.src;
            }),
        ),
      ),
    images,
  );
  const badIcons = images.filter((icon, i) => sizes[i] === "failed" || (icon.sizes !== "any" && icon.type !== "image/svg+xml" && sizes[i] !== icon.sizes));
  report(badIcons.length === 0, "icons load in their declared sizes", [...new Set(images.map((icon, i) => `${icon.src} ${sizes[i]}`))].join(", "));
  const metas = await page.evaluate(() => ({
    theme: [...document.querySelectorAll('meta[name="theme-color"]')].map((meta) => `${meta.getAttribute("content")} ${meta.getAttribute("media")}`),
    apple: document.querySelector('meta[name="apple-mobile-web-app-capable"]')?.getAttribute("content"),
    touchIcon: document.querySelector('link[rel="apple-touch-icon"]')?.getAttribute("href"),
  }));
  report(metas.theme.length === 2 && metas.apple === "yes" && !!metas.touchIcon, "theme-color (light, dark) and Apple web-app metas", metas.theme.join("; "));

  // ---- service worker ------------------------------------------------------------------
  const swResponse = await context.request.get(`${BASE}/sw.js`);
  report(swResponse.ok() && /javascript/.test(swResponse.headers()["content-type"] ?? ""), "/sw.js is served as a script", `${swResponse.status()} ${swResponse.headers()["content-type"] ?? ""}`);
  await page.evaluate(() => navigator.serviceWorker.ready.then(() => undefined));
  await page.reload();
  await shellUp(page);
  const controller = await page.evaluate(() => navigator.serviceWorker.controller?.scriptURL ?? null);
  report(controller === `${BASE}/sw.js`, "the worker controls the page after a reload", String(controller));

  const cdp = await context.newCDPSession(page);
  const { errors: manifestErrors } = await cdp.send("Page.getAppManifest");
  report(manifestErrors.length === 0, "Chromium parses the manifest without errors", JSON.stringify(manifestErrors));
  const { installabilityErrors } = await cdp.send("Page.getInstallabilityErrors");
  report(installabilityErrors.length === 0, "Page.getInstallabilityErrors is empty", JSON.stringify(installabilityErrors));
  // Observed: with a second CDP session attached, navigator.onLine stays true when Playwright
  // takes the context offline below.
  await cdp.detach();

  const cached = () =>
    page.evaluate(async () => {
      const out = {};
      for (const name of await caches.keys()) out[name] = (await (await caches.open(name)).keys()).map((request) => new URL(request.url).pathname + new URL(request.url).search);
      return out;
    });
  const precache = await page.evaluate(async () => {
    const text = await (await fetch("/sw.js", { cache: "no-store" })).text();
    return [...text.matchAll(/\/(?:assets\/[\w.-]+|[\w.-]+\.(?:html|png|svg|webmanifest))/g)].map((m) => m[0]);
  });
  const built = await page.evaluate(() => [...document.querySelectorAll("script[src], link[rel=stylesheet]")].map((el) => new URL(el.src || el.href).pathname));
  const before = await cached();
  const names = Object.keys(before);
  const keys = Object.values(before).flat();
  report(names.length === 1 && names[0].startsWith("tabayyun-shell-"), "one cache, named with the build id", names.join(", "));
  report(keys.includes("/index.html") && built.length > 0 && built.every((path) => keys.includes(path) && precache.includes(path)), "the cache holds index.html and the built scripts and styles", `${keys.length} entries; page loads ${built.join(", ")}`);
  const foreign = (list) => list.filter((key) => /^\/(api|healthz|share)(\/|$)/.test(key) || key.includes("?"));
  report(foreign(keys).length === 0, "the cache holds no API answer and no /share/ URL", foreign(keys).join(", "));

  // ---- the app's pages, online: API answers come from the network ------------------------
  const me = await context.request.get(`${BASE}/api/auth/me`);
  const signedIn = me.ok();
  const table = (name) => `[role=region][aria-label="${name}"] tbody tr`;
  // Each page of Behaviour 1 with what it must show before it is measured: its heading and
  // a piece of its content (`ready`, a Playwright selector inside <main>).
  const pages = [
    { name: "overview", path: "/", heading: /^Overview$/, ready: table("Worst series, lowest value first") },
    { name: "findings", path: "/findings", heading: /^Findings$/, ready: '[role=region][aria-label="Findings"] [role=row] a' },
    { name: "series list", path: "/series", heading: /^Series$/, ready: table("Series by name") },
    { name: "runs", path: "/runs", heading: /^Runs$/, ready: table("Runs, newest first") },
    { name: "new run", path: "/runs/new", heading: /^New run$/, ready: "form input[type=file]" },
    { name: "compare (empty)", path: "/compare", heading: /^Compare series$/, ready: '[aria-label="Series to compare"]', says: /^Choose at least 2 series to compare/ },
    { name: "sources", path: "/sources", heading: /^Sources$/, ready: table("Sources by name") },
    { name: "suites", path: "/suites", heading: /^Suites$/, ready: table("Suites, newest first") },
    { name: "alerts", path: "/alerts", heading: /^Alerts$/, ready: table("Alert rules by name") },
    // What was shared with the caller: an install's own user has nothing, the page is its empty state.
    { name: "shared", path: "/shared", heading: /^Shared with me$/, ready: "h1 ~ *" },
    { name: "account", path: "/settings/account", heading: /^Account$/, ready: 'h2:text-is("Signed-in devices")' },
    { name: "admin members", path: "/admin?tab=members", heading: /^Admin$/, ready: 'h2:text-is("Members")' },
    { name: "admin workspaces", path: "/admin?tab=workspaces", heading: /^Admin$/, ready: 'h2:text-is("New workspace")' },
    { name: "admin teams", path: "/admin?tab=teams", heading: /^Admin$/, ready: 'h2:text-is("New team")' },
    { name: "admin publish", path: "/admin?tab=publish", heading: /^Admin$/, ready: 'h2:text-is("Add a target")' },
    { name: "admin shares", path: "/admin?tab=shares", heading: /^Admin$/, ready: 'h2:has-text("Shares of")' },
    { name: "admin audit", path: "/admin?tab=audit", heading: /^Admin$/, ready: table("Audit events, newest first") },
  ];
  if (signedIn) {
    // The data the pages need. A list that cannot be read, or holds too little, fails the
    // check by name: a page that was not measured is not a page that passed.
    const missing = [];
    const fixture = async (what, path, atLeast, pagesLost) => {
      const response = await context.request.get(BASE + path);
      const items = response.ok() ? (await response.json().catch(() => ({}))).items : undefined;
      if (Array.isArray(items) && items.length >= atLeast) return items;
      const why = !response.ok() ? `GET ${path} answered ${response.status()}` : !Array.isArray(items) ? `GET ${path} has no items` : `${items.length} of ${atLeast} needed`;
      missing.push(`${what} (${why}; not measured: ${pagesLost})`);
      return null;
    };
    const series = await fixture("two series", "/api/series?limit=3", 2, "series detail, compare (two series)");
    const runs = await fixture("a run", "/api/runs?limit=1", 1, "run report");
    const sources = await fixture("a source", "/api/sources", 1, "source detail");
    const suites = await fixture("a suite", "/api/suites", 1, "suites with rows, suite detail");
    const rules = await fixture("an alert rule", "/api/alerts", 1, "alerts with rows, alert rule detail");
    report(missing.length === 0, "the install has the data the pages need", missing.length ? `missing: ${missing.join("; ")}` : "two series, a run, a source, a suite, an alert rule");
    const escape = (text) => new RegExp(`^${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`);
    if (series) {
      pages.push({ name: "series detail", path: `/series/${series[0].id}`, heading: escape(series[0].name), ready: "canvas" });
      pages.push({ name: "compare (two series)", path: `/compare?series=${series[0].id},${series[1].id}`, heading: /^Compare .+ and /, ready: "canvas" });
    }
    if (runs) pages.push({ name: "run report", path: `/runs/${runs[0].id}`, heading: /^Run /, ready: 'h2:has-text("Findings")' });
    if (sources) pages.push({ name: "source detail", path: `/sources/${sources[0].id}`, heading: escape(sources[0].name), ready: 'h2:text-is("History")' });
    if (suites) pages.push({ name: "suite detail", path: `/suites/${suites[0].id}`, heading: escape(suites[0].name), ready: 'h2:text-is("Run history")' });
    if (rules) pages.push({ name: "alert rule detail", path: `/alerts/${rules[0].id}`, heading: escape(rules[0].name), ready: 'h2:text-is("Notifications")' });

    const wide = [];
    const checked = [];
    let small = [];
    const notReady = [];
    for (const expected of pages) {
      const { name, path } = expected;
      await page.goto(BASE + path);
      const problem = await ready(page, expected);
      if (problem) {
        notReady.push(`${name}: ${problem}`);
        continue;
      }
      const size = await page.evaluate((width) => ({
        scroll: document.documentElement.scrollWidth,
        inner: window.innerWidth,
        heading: document.querySelector("main h1")?.textContent ?? "",
        // What sticks out, for whoever has to fix it.
        out: [...document.querySelectorAll("main *")]
          .filter((el) => el.getBoundingClientRect().right > width + 1 && !el.closest("[data-scroll-region], [role=region][tabindex], .overflow-x-auto, .overflow-auto"))
          .slice(0, 3)
          .map((el) => `${el.tagName.toLowerCase()}.${String(el.className).split(" ").slice(0, 3).join(".")}`),
      }), WIDTH);
      checked.push(`${name} ${size.scroll}`);
      // With a phone's viewport emulated, a page that is too wide widens the layout viewport
      // with it (innerWidth grows too): both are held against the device's width.
      if (size.scroll > WIDTH || size.inner > WIDTH) wide.push(`${name}: scrollWidth ${size.scroll}, innerWidth ${size.inner} [${size.out.join(" | ")}]`);
      if (name === "overview") {
        // Behaviour 2, measured where there is a layout: the bar, the header's button, the menu.
        small = await page.evaluate(() => [...document.querySelectorAll('nav[aria-label="Primary"] a, nav[aria-label="Primary"] button, header button')].filter((el) => el.getBoundingClientRect().height < 44).map((el) => el.textContent));
        await page.getByRole("button", { name: "Menu" }).click();
        small.push(...(await page.evaluate(() => [...document.querySelectorAll("#app-menu a, #app-menu button")].filter((el) => el.getBoundingClientRect().height < 44).map((el) => el.textContent))));
        const links = await page.locator("#app-menu a").count();
        await page.keyboard.press("Escape");
        report(links >= 11, "the menu lists the destinations", `${links} links`);
      }
    }
    report(notReady.length === 0, `all ${pages.length} pages showed their content`, notReady.join("; "));
    report(wide.length === 0 && checked.length > 0, `no sideways scroll at ${WIDTH} px on the ${checked.length} pages measured`, wide.length ? wide.join("; ") : `scrollWidth = innerWidth = ${WIDTH}; scrollWidth: ${checked.join(", ")}`);
    report(small.length === 0, "bar, Menu button and menu items are at least 44 px high", small.join(", "));
    const bar = await page.evaluate(() => {
      const nav = document.querySelector('nav[aria-label="Primary"]');
      const main = document.querySelector("footer") ?? document.querySelector("main");
      window.scrollTo(0, document.documentElement.scrollHeight);
      return nav && main ? { top: nav.getBoundingClientRect().top, contentEnd: main.getBoundingClientRect().bottom, fixed: getComputedStyle(nav).position } : null;
    });
    report(!!bar && bar.fixed === "fixed" && bar.contentEnd <= bar.top, "the bottom bar is fixed and the page ends above it", JSON.stringify(bar));
  } else {
    skip("no sideways scroll at 390 px", `no session: GET /api/auth/me answered ${me.status()}; run against an API in dev sign-in mode`);
    await page.goto(`${BASE}/`);
    await shellUp(page);
    await page.waitForTimeout(1500);
  }
  const fromWorker = apiResponses.filter((response) => response.fromServiceWorker());
  report(apiResponses.length > 0 && fromWorker.length === 0, "no API response came from the service worker", `${apiResponses.length} API responses online, ${fromWorker.length} from the worker`);

  // ---- offline ----------------------------------------------------------------------------
  const failedApi = [];
  page.on("requestfailed", (request) => {
    if (new URL(request.url()).pathname.startsWith("/api/")) failedApi.push(request.url());
  });
  await page.goto(`${BASE}/findings`);
  await shellUp(page);
  await page.waitForTimeout(1500);
  const onlineCount = apiResponses.length;
  await context.setOffline(true);
  await page.reload();
  await shellUp(page);
  const notice = await page.getByText(OFFLINE).first().waitFor({ timeout: 10_000 }).then(() => true, () => false);
  report(notice, "an offline reload renders the shell with the offline notice", await page.evaluate(() => `navigator.onLine ${navigator.onLine}`));
  await page.waitForTimeout(1500);
  const offlineAnswers = apiResponses.slice(onlineCount);
  report(offlineAnswers.length === 0 && failedApi.length > 0, "offline, API requests fail and none is answered", `${failedApi.length} failed, ${offlineAnswers.length} answered`);

  await page.goto(`${BASE}/share/pwa-check-not-a-token`);
  await shellUp(page);
  const shareNotice = await page.getByText(OFFLINE).first().waitFor({ timeout: 10_000 }).then(() => true, () => false);
  report(shareNotice, "an offline /share/ navigation renders the shell too", new URL(page.url()).pathname);
  const after = await cached();
  report(JSON.stringify(after) === JSON.stringify(before), "the cache is as it was: nothing stored under a navigation's URL", `${Object.values(after).flat().length} entries`);
  await context.setOffline(false);
  await context.close();
} finally {
  await browser.close();
}
console.log(failed === 0 ? "\nAll checks passed." : `\n${failed} check(s) failed or were skipped.`);
process.exit(failed === 0 ? 0 : 1);
