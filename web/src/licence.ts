// The install's licence (spec 095): the state every signed-in user sees, the admin's view of
// it, and how a refusal of the licence is recognised in an answer of the api.
import { ApiError, apiGet } from "./api";

export type LicenceState = "off" | "valid" | "expiring" | "grace" | "expired" | "not_yet_valid" | "invalid" | "missing";

/** `GET /api/licence`: the state and the warning to show; no customer, no limit. */
export type Licence = {
  state: LicenceState;
  expires_at: string | null;
  days_left: number | null;
  /** A short text for every state but `off` and `valid`. */
  warning: string | null;
  /** The optional features that are off now; empty with licensing off. */
  unlicensed_features: string[];
};

export type LicenceEntitlements = {
  /** Null is no limit. */
  max_series: number | null;
  max_seats: number | null;
  /** Check packs beyond the generic one; `*` is all. */
  check_packs: string[];
  /** Optional features; `*` is all. */
  features: string[];
};

/** Counts of the whole install. `invited` are open invitations to people without a seat. */
export type LicenceUsage = { series: number; seats: number; invited: number };

/** `GET /api/admin/licence`: the licence and its usage, for org admins. */
export type AdminLicence = Licence & {
  id: string | null;
  customer: string | null;
  issued_at: string | null;
  not_before: string | null;
  key_id: string | null;
  grace_days: number | null;
  /** Why the state is `invalid` or `missing`, in words. */
  reason: string | null;
  entitlements: LicenceEntitlements | null;
  usage: LicenceUsage | null;
};

export const licenceKeys = { state: ["licence"] as const, admin: ["admin", "licence"] as const };

export const licenceApi = {
  get: () => apiGet<Licence>("/api/licence"),
  admin: () => apiGet<AdminLicence>("/api/admin/licence"),
};

/** The optional features a licence can name, as a sentence names them. */
export const FEATURE_NAMES: Record<string, string> = {
  explorer: "the Explorer",
  embeds: "embedded charts",
  flight: "the Arrow Flight service",
  plugins: "plugin checks",
  api_tokens: "API tokens and service accounts",
  reports: "quality reports",
  repair_flows: "repair flows",
};

/** A feature as a sentence names it; a name this page does not know is shown as it is. */
export const featureName = (feature: string): string => FEATURE_NAMES[feature] ?? feature;

/** What the api refuses because of the licence: a feature that is not part of it, or a limit. */
export type LicenceRefusal =
  | { code: "licence_required"; feature: string }
  | { code: "licence_limit"; limit: "max_series" | "max_seats"; allowed: number; used: number };

/** The refusal in a `detail` (or in the `licence` field of a `no_access` answer), or null. */
export function refusalOf(value: unknown): LicenceRefusal | null {
  if (!value || typeof value !== "object") return null;
  const d = value as Record<string, unknown>;
  if (d.code === "licence_required" && typeof d.feature === "string") return { code: "licence_required", feature: d.feature };
  if (
    d.code === "licence_limit" &&
    (d.limit === "max_series" || d.limit === "max_seats") &&
    typeof d.allowed === "number" &&
    typeof d.used === "number"
  ) {
    return { code: "licence_limit", limit: d.limit, allowed: d.allowed, used: d.used };
  }
  return null;
}

/** The licence's refusal an error carries (a 403 whose detail names it), or null. */
export function licenceRefusal(error: unknown): LicenceRefusal | null {
  if (!(error instanceof ApiError) || error.status !== 403) return null;
  return refusalOf((error.body as { detail?: unknown } | null)?.detail);
}

/** The feature a page was refused for because it is not part of the licence, or null. */
export function featureNotLicensed(error: unknown): string | null {
  const refusal = licenceRefusal(error);
  return refusal?.code === "licence_required" ? refusal.feature : null;
}

/** A refusal in words, for an error line. */
export function refusalText(refusal: LicenceRefusal): string {
  if (refusal.code === "licence_required") return `This installation's licence does not include ${featureName(refusal.feature)}`;
  const what = refusal.limit === "max_series" ? "series" : refusal.allowed === 1 ? "seat" : "seats";
  if (refusal.allowed === 0) return `This installation's licence allows no new ${what} at the moment`;
  return `This installation's licence allows ${refusal.allowed} ${what}, and ${refusal.used} are in use`;
}
