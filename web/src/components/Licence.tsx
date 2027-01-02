// What a signed-in page shows of the licence (spec 095): the banner of a warning, and the
// panel a page shows in place of an error when its feature is not part of the licence.
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { featureName, licenceApi, licenceKeys, type Licence } from "../licence";

const DISMISSED_KEY = "tabayyun.licence.dismissed";

/** What a dismissed banner is remembered by: the same end, so that a renewed licence that
 * is about to end again is shown again. */
const dismissalOf = (licence: Licence): string => `${licence.state}:${licence.expires_at ?? ""}`;

function readDismissed(): string | null {
  try {
    return window.sessionStorage.getItem(DISMISSED_KEY);
  } catch {
    return null;
  }
}

function writeDismissed(value: string): void {
  try {
    window.sessionStorage.setItem(DISMISSED_KEY, value);
  } catch {
    // No session storage (a private window): dismissed until the page is loaded again.
  }
}

/** The feature's name when the licence leaves it out, else null: for a page that still lists
 * what exists (so that it can be removed) and offers nothing new. It reads the answer the
 * banner already asked for. */
export function useNotLicensed(feature: string): string | null {
  const licence = useQuery({ queryKey: licenceKeys.state, queryFn: licenceApi.get, retry: false, staleTime: 300_000 });
  return licence.data?.unlicensed_features?.includes(feature) ? feature : null;
}

/** The licence's warning on every signed-in page: 30 days before the end, in the grace days,
 * and whenever the licence gives nothing (ended, not yet valid, not valid, missing). It can
 * be dismissed for the browser session while the licence is only about to end; every other
 * state stays. Nothing is shown with licensing off, with a valid licence, or when the state
 * could not be read. */
export function LicenceBanner({ enabled }: { enabled: boolean }) {
  const licence = useQuery({ queryKey: licenceKeys.state, queryFn: licenceApi.get, enabled, retry: false, staleTime: 300_000 });
  const [dismissed, setDismissed] = useState<string | null>(readDismissed);
  const found = licence.data;
  if (!found?.warning) return null;
  const dismissible = found.state === "expiring";
  if (dismissible && dismissed === dismissalOf(found)) return null;
  const urgent = found.state !== "expiring" && found.state !== "grace";
  const tone = urgent
    ? "border-red-300 bg-red-50 text-red-900 dark:border-red-800 dark:bg-red-950 dark:text-red-100"
    : "border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-700 dark:bg-amber-950 dark:text-amber-100";
  return (
    <div role={urgent ? "alert" : "status"} aria-label="Licence" className={`border-b ${tone}`}>
      <div className="mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-2 px-4 py-2 text-sm">
        <p>{found.warning}</p>
        {dismissible && (
          <button
            type="button"
            className="min-h-9 rounded px-2 font-medium underline underline-offset-2"
            onClick={() => {
              const value = dismissalOf(found);
              writeDismissed(value);
              setDismissed(value);
            }}
          >
            Dismiss <span className="sr-only">the licence notice</span>
          </button>
        )}
      </div>
    </div>
  );
}

/** In place of a page or a section whose feature is not part of the licence: a short panel,
 * not an error. */
export function NotLicensed({ feature }: { feature: string }) {
  return (
    <section
      aria-label="Not part of this licence"
      className="rounded-lg border border-slate-200 bg-white p-4 text-sm dark:border-slate-800 dark:bg-slate-900"
    >
      <p className="font-medium">Not part of this licence</p>
      <p className="mt-1 text-slate-700 dark:text-slate-300">
        This installation&apos;s licence does not include {featureName(feature)}. An admin sees what the licence covers under Admin,
        Licence.
      </p>
    </section>
  );
}
