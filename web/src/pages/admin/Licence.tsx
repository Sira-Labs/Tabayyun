import { useQuery } from "@tanstack/react-query";
import { formatLocalTime } from "../../format";
import { featureName, licenceApi, licenceKeys, type AdminLicence, type LicenceState } from "../../licence";
import { ErrorLine, panelClass } from "./ui";

const STATE_LABELS: Record<LicenceState, string> = {
  off: "Off",
  valid: "Valid",
  expiring: "Ends soon",
  grace: "Ended, in its grace period",
  expired: "Ended",
  not_yet_valid: "Not yet valid",
  invalid: "Not valid",
  missing: "Missing",
};

const STATE_TONES: Partial<Record<LicenceState, string>> = {
  valid: "bg-emerald-700 text-white",
  expiring: "bg-amber-200 text-amber-950",
  grace: "bg-amber-200 text-amber-950",
};
const STATE_BAD = "bg-red-700 text-white";

const mutedClass = "text-slate-600 dark:text-slate-400";

/** A count against its limit: `12 of 100`, or `12 (no limit)`. */
export function usedOf(used: number, limit: number | null | undefined): string {
  return limit === null || limit === undefined ? `${used} (no limit)` : `${used} of ${limit}`;
}

/** A list of a licence as words: `*` is everything, none is said. */
function listed(names: string[], all: string, none: string, name: (n: string) => string = (n) => n): string {
  if (names.includes("*")) return all;
  return names.length ? names.map(name).join(", ") : none;
}

/** The packs whose checks run: the generic one always, then those the licence names. */
export function packs(named: string[]): string {
  if (named.includes("*")) return "Every pack";
  const others = named.filter((pack) => pack !== "tby");
  return others.length ? ["tby", ...others].join(", ") : "The generic checks (tby) only";
}

function Row({ term, children }: { term: string; children: React.ReactNode }) {
  return (
    <div className="grid grid-cols-1 gap-1 py-1 sm:grid-cols-[12rem_1fr]">
      <dt className={`text-sm ${mutedClass}`}>{term}</dt>
      <dd className="text-sm">{children}</dd>
    </div>
  );
}

function Usage({ licence }: { licence: AdminLicence }) {
  const usage = licence.usage;
  if (!usage) return null;
  // What the file names holds while the licence is valid, about to end or in its grace period.
  const holds = licence.state === "valid" || licence.state === "expiring" || licence.state === "grace";
  const limits = holds ? licence.entitlements : null;
  const seatsLeft = limits?.max_seats === null || limits?.max_seats === undefined ? null : limits.max_seats - usage.seats;
  const tooManyInvited = seatsLeft !== null && usage.invited > Math.max(seatsLeft, 0);
  return (
    <section aria-labelledby="licence-usage-heading" className={`${panelClass} space-y-1`}>
      <h3 id="licence-usage-heading" className="font-medium">
        Usage
      </h3>
      <p className={`text-xs ${mutedClass}`}>Counted over the whole installation, not this organisation alone.</p>
      <dl>
        <Row term="Series">{holds ? usedOf(usage.series, limits?.max_series) : `${usage.series} (none can be added)`}</Row>
        <Row term="Seats">{holds ? usedOf(usage.seats, limits?.max_seats) : `${usage.seats} (none can be added)`}</Row>
        <Row term="Open invitations">
          {usage.invited} to people without a seat
          {tooManyInvited && (
            <span role="status" className="mt-1 block text-amber-900 dark:text-amber-200">
              {seatsLeft !== null && seatsLeft > 0
                ? `Only ${seatsLeft} of them can be accepted: the others wait until a seat is free.`
                : "None of them can be accepted until a seat is free."}
            </span>
          )}
        </Row>
      </dl>
    </section>
  );
}

/** Licence tab (spec 095), for org admins: whom the licence is for, its period and state,
 * what it allows and how much of each limit is used; the reason when it is not valid. With
 * licensing off it says so in one sentence. */
export function Licence() {
  const licence = useQuery({ queryKey: licenceKeys.admin, queryFn: licenceApi.admin });
  const found = licence.data;
  return (
    <section aria-labelledby="licence-heading" className="space-y-4">
      <h2 id="licence-heading" className="font-semibold">
        Licence
      </h2>
      {licence.isPending && <p>Loading the licence…</p>}
      <ErrorLine error={licence.error} prefix="Could not load the licence" />
      {found?.state === "off" && <p>Licensing is off on this installation: nothing is limited and no licence is needed.</p>}
      {found && found.state !== "off" && (
        <>
          <div className={`${panelClass} space-y-2`}>
            <p>
              <span className={`rounded px-2 py-0.5 text-xs font-medium ${STATE_TONES[found.state] ?? STATE_BAD}`}>
                {STATE_LABELS[found.state]}
              </span>
            </p>
            {found.warning && <p className="text-sm">{found.warning}</p>}
            {found.reason && (
              <p role="alert" className="text-sm text-red-700 dark:text-red-400">
                Why: {found.reason}.
              </p>
            )}
            {found.id && (
              <dl>
                <Row term="Customer">{found.customer}</Row>
                <Row term="Licence id">
                  <span className="font-mono text-xs">{found.id}</span>
                </Row>
                <Row term="Issued">{found.issued_at ? formatLocalTime(found.issued_at) : "—"}</Row>
                {found.not_before && <Row term="Valid from">{formatLocalTime(found.not_before)}</Row>}
                <Row term="Ends">
                  {found.expires_at ? formatLocalTime(found.expires_at) : "—"}
                  {found.days_left !== null && found.days_left >= 0 && ` (${found.days_left} ${found.days_left === 1 ? "day" : "days"} left)`}
                </Row>
                <Row term="Grace period">{found.grace_days} days after the end</Row>
                <Row term="Signed with key">
                  <span className="font-mono text-xs">{found.key_id}</span>
                </Row>
              </dl>
            )}
          </div>
          {found.entitlements && (
            <section aria-labelledby="licence-allows-heading" className={`${panelClass} space-y-1`}>
              <h3 id="licence-allows-heading" className="font-medium">
                What the licence names
              </h3>
              {found.state !== "valid" && found.state !== "expiring" && found.state !== "grace" && (
                <p className="text-sm text-red-700 dark:text-red-400">None of this holds in the licence&apos;s present state.</p>
              )}
              <dl>
                <Row term="Series">{found.entitlements.max_series ?? "No limit"}</Row>
                <Row term="Seats">{found.entitlements.max_seats ?? "No limit"}</Row>
                <Row term="Check packs">{packs(found.entitlements.check_packs)}</Row>
                <Row term="Features">{listed(found.entitlements.features, "Every optional feature", "No optional feature", featureName)}</Row>
              </dl>
            </section>
          )}
          <Usage licence={found} />
        </>
      )}
    </section>
  );
}
