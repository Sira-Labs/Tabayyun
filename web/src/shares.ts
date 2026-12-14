// Shares in the browser (spec 041, over the API of spec 040 and ADR-0020): types and calls of
// the management API, the two doors a share is read through, and the pure helpers the dialog,
// the reader and the inventory share: the sentence that says what a share shows, the expiry
// choices, the scope a page turns into and the words of a refusal.
import { ApiError, apiBlob, apiGet, apiSend, type RequestOptions } from "./api";
import { fileNameOf } from "./download";
import { SEVERITIES, STATUSES, severitiesOf, statusesOf, type InboxFinding, type InboxSearch } from "./findingsInbox";
import { formatLocalTime } from "./format";
import { daysOf, type Overview, type OverviewSearch } from "./overview";
import { REPORT_FILE_PATH, type ReportContent, type ReportFile } from "./reports";
import { searchOfRange, type ChartResponse, type ProfileResponse, type Range } from "./seriesChart";
import type { CorrectedScore, FindingStatus, Page, Severity } from "./types";

export type ResourceType = "series" | "findings" | "overview" | "report";
export type SubjectType = "user" | "team" | "link";
/** The layer a series share reads. */
export type ShareLayer = "raw" | "corrected";

/** A scope's window: no limit, a fixed span in ns, or the days before the moment of reading. */
export type ScopeWindow = null | { from_ns: number; to_ns: number } | { last_days: number };
/** A window resolved at the moment of a request. */
export type ResolvedWindow = { from_ns: number; to_ns: number };

export type SeriesScope = { layer?: ShareLayer; window?: ScopeWindow };
export type FindingsFilter = {
  series_id?: string;
  check_id?: string;
  severity?: Severity[];
  /** `all`, or the statuses listed; a stored scope always has it. */
  status?: "all" | FindingStatus[];
  asset?: string;
  source?: string;
};
export type FindingsScope = { filter?: FindingsFilter; window?: ScopeWindow };
export type OverviewScope = { days?: number; asset?: string; source?: string };
/** A report share (spec 049) is of the report with every issue it keeps: nothing narrows it. */
export type ReportScope = Record<string, never>;
export type ShareScope = SeriesScope | FindingsScope | OverviewScope | ReportScope;

export type ShareState = "active" | "expired" | "revoked" | "resource_deleted";

/** A share as the management API shows it. */
export type Share = {
  id: string;
  resource_type: ResourceType;
  resource_id: string | null;
  resource_name: string | null;
  subject: { type: SubjectType; id: string | null; name: string | null };
  role: string;
  scope: ShareScope;
  label: string | null;
  expires_at: string | null;
  has_password: boolean;
  view_count: number;
  last_viewed_at: string | null;
  created_by: { id: string; name: string | null } | null;
  created_at: string;
  updated_at: string;
  state: ShareState;
  ended_at: string | null;
};
/** The answer to a creation: a link's token and page path are in it, this once. */
export type ShareCreated = Share & { token?: string | null; path?: string | null };
export type SharePage = { items: Share[]; next: string | null };

export type NewShare = {
  resource_type: ResourceType;
  resource_id?: string;
  subject: { type: SubjectType; id?: string };
  scope?: ShareScope;
  label?: string;
  expires_at?: string;
  password?: string;
};

export type SubjectUser = { id: string; name: string; email: string };
export type SubjectTeam = { id: string; name: string };
export type Subjects = { users: SubjectUser[]; teams: SubjectTeam[] };

export type StateFilter = "active" | "ended" | "all";
export type ShareListQuery = { resource_type?: ResourceType; resource_id?: string; state?: StateFilter; cursor?: string | null };

/** What a door says about its share. */
export type ShareSummary = {
  resource_type: ResourceType;
  resource_name: string | null;
  scope: ShareScope;
  role: string;
  expires_at: string | null;
  workspace: string;
  window: ResolvedWindow | null;
};

/** A series as a share shows it: no source and no free-form metadata. */
export type SharedSeries = {
  id: string;
  external_id: string;
  name: string;
  unit: string | null;
  kind: string;
  latest_score: { overall: number; computed_at: string } | null;
  corrected_score: CorrectedScore | null;
  open_findings: number;
  last_run_at: string | null;
  physical_min: number | null;
  physical_max: number | null;
};

/** An issue of a shared report in the door's list: its days (both included, UTC) and when it
 * was made. What made it and what became of its email are not shared. */
export type SharedIssueRef = { id: string; window_start: string; window_end: string; generated_at: string };
/** A report as a share shows it: no recipients, no schedule. `source` is a name. */
export type SharedReport = { name: string; days: number; asset: string | null; source: string | null; issues: SharedIssueRef[] };
/** An issue of a shared report with the numbers it stored. */
export type SharedIssue = SharedIssueRef & { content: ReportContent };

/** A grant of the caller, as `GET /api/shared-with-me` lists it. */
export type SharedWithMe = {
  id: string;
  resource_type: ResourceType;
  resource_name: string | null;
  workspace: string;
  scope: ShareScope;
  role: string;
  expires_at: string | null;
  via: "user" | "team";
  team?: string | null;
};

function query(params: Record<string, string | number | null | undefined>): string {
  const q = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value !== undefined && value !== null && value !== "") q.set(key, String(value));
  const s = q.toString();
  return s ? `?${s}` : "";
}

export const sharesApi = {
  list: (q: ShareListQuery = {}) => apiGet<SharePage>(`/api/shares${query(q)}`),
  create: (body: NewShare) => apiSend<ShareCreated>("POST", "/api/shares", body),
  revoke: (id: string) => apiSend<void>("DELETE", `/api/shares/${encodeURIComponent(id)}`),
  subjects: (q: string) => apiGet<Subjects>(`/api/shares/subjects${query({ q: q.trim() })}`),
  sharedWithMe: () => apiGet<{ items: SharedWithMe[] }>("/api/shared-with-me"),
};

/** Query keys of the management side; all start with `"shares"`. */
export const sharesKeys = {
  all: ["shares"] as const,
  list: (q: ShareListQuery) => ["shares", "list", q.resource_type ?? "", q.resource_id ?? "", q.state ?? "active"] as const,
  subjects: (q: string) => ["shares", "subjects", q.trim()] as const,
  withMe: ["shares", "with-me"] as const,
};

// ---- the two doors ----

export const PASSWORD_HEADER = "X-Tabayyun-Share-Password";
const LINK_DOOR = "/api/share/";
/** How many findings a reader loads at a time. */
export const READER_PAGE = 50;

/** The door of a link: no login. */
export function linkDoor(token: string): string {
  return `${LINK_DOOR}${encodeURIComponent(token)}`;
}

/** The door of a grant: the signed-in grantee. */
export function grantDoor(shareId: string): string {
  return `/api/shared/${encodeURIComponent(shareId)}`;
}

export type Door = {
  summary: () => Promise<ShareSummary>;
  series: () => Promise<SharedSeries>;
  chart: (range: Range | null, widthPx: number) => Promise<ChartResponse>;
  profile: () => Promise<ProfileResponse>;
  findings: (cursor?: string | null, limit?: number) => Promise<Page<InboxFinding>>;
  overview: () => Promise<Overview>;
  /** A report share: the report with its issues, one issue, and an issue's PDF or CSV under
   * the file name the API gives it. */
  report: () => Promise<SharedReport>;
  reportIssue: (issueId: string) => Promise<SharedIssue>;
  reportFile: (issueId: string, kind: ReportFile) => Promise<{ blob: Blob; name: string }>;
};

/** The read-only routes behind a door. A link's door is anonymous: its requests name no
 * workspace and a 401 is the page's (the password form), and a password travels with each of
 * them, percent-encoded, in a header. A grant's door is the signed-in app's. */
export function doorOf(base: string, password?: string | null): Door {
  const anonymous = base.startsWith(LINK_DOOR);
  const options: RequestOptions | undefined = anonymous
    ? { anonymous: true, ...(password ? { headers: { [PASSWORD_HEADER]: encodeURIComponent(password) } } : {}) }
    : undefined;
  const get = <T>(path: string) => apiGet<T>(`${base}${path}`, options);
  return {
    summary: () => get<ShareSummary>(""),
    series: () => get<SharedSeries>("/series"),
    chart: (range, widthPx) => get<ChartResponse>(`/chart${query({ ...(range ? searchOfRange(range) : {}), width_px: widthPx })}`),
    profile: () => get<ProfileResponse>("/profile"),
    findings: (cursor, limit = READER_PAGE) => get<Page<InboxFinding>>(`/findings${query({ cursor, limit })}`),
    overview: () => get<Overview>("/overview"),
    report: () => get<SharedReport>("/report"),
    reportIssue: (issueId) => get<SharedIssue>(`/report/issues/${encodeURIComponent(issueId)}`),
    // Fetched and then saved, as the app's other downloads: a plain link could not send the
    // password, and would put the link's token into the browser's download history.
    reportFile: async (issueId, kind) => {
      const { blob, headers } = await apiBlob(`${base}/report/issues/${encodeURIComponent(issueId)}/${REPORT_FILE_PATH[kind]}`, options);
      return { blob, name: fileNameOf(headers, REPORT_FILE_PATH[kind]) };
    },
  };
}

/** The search of the two pages that read a share: `?issue=` names the chosen issue of a
 * report share (spec 049); anything else is dropped. */
export function validateIssueSearch(search: Record<string, unknown>): { issue?: string } {
  return typeof search.issue === "string" && search.issue !== "" ? { issue: search.issue } : {};
}

// A door's base holds a link's token. Query keys are kept, compared and shown by tooling, so
// they carry a number that stands for the base instead; the table lives as long as the page.
const doorNumbers = new Map<string, number>();

/** A stand-in for a door in query keys: the same for the same door, and nothing of its token. */
export function doorKey(base: string): string {
  let n = doorNumbers.get(base);
  if (n === undefined) {
    n = doorNumbers.size + 1;
    doorNumbers.set(base, n);
  }
  return `door-${n}`;
}

// ---- what a share shows, in words ----

const STATUS_WORDS: Record<FindingStatus, string> = { open: "open", acked: "acknowledged", muted: "muted", resolved: "resolved" };
export const MAX_LAST_DAYS = 3650;
export const DEFAULT_LAST_DAYS = 30;
export const LABEL_MAX = 120;
export const PASSWORD_MIN = 8;
export const PASSWORD_MAX = 200;

/** `a`, `a and b`, `a, b and c`. */
function listed(words: readonly string[], joiner = "and"): string {
  if (words.length <= 1) return words.join("");
  return `${words.slice(0, -1).join(", ")} ${joiner} ${words.at(-1)}`;
}

function daysWords(days: number): string {
  return days === 1 ? "the last day" : `the last ${days} days`;
}

/** A window in words: local times with their zone. A relative window names its days and,
 * when the door resolved it, the span that is at this moment. */
function windowWords(window: ScopeWindow | undefined, resolved?: ResolvedWindow | null): string {
  if (!window) return "";
  if ("last_days" in window) {
    const now = resolved ? ` (now ${formatLocalTime(resolved.from_ns)} to ${formatLocalTime(resolved.to_ns)})` : "";
    return `${daysWords(window.last_days)}${now}`;
  }
  return `${formatLocalTime(window.from_ns)} to ${formatLocalTime(window.to_ns)}`;
}

function seriesText(scope: SeriesScope, resolved?: ResolvedWindow | null): string {
  const what = `The ${scope.layer === "corrected" ? "corrected" : "raw"} values of the series with its profile and findings`;
  const window = scope.window ?? null;
  if (!window) return `${what}, over all of its time.`;
  return "last_days" in window ? `${what}, of ${windowWords(window, resolved)}.` : `${what}, from ${windowWords(window)}.`;
}

function findingsText(scope: FindingsScope, resolved?: ResolvedWindow | null): string {
  const filter = scope.filter ?? {};
  const status = filter.status ?? ["open", "acked"];
  const statuses = status === "all" ? [] : STATUSES.filter((s) => status.includes(s));
  const head =
    status === "all" || statuses.length === STATUSES.length
      ? "Findings of every status"
      : `Findings that are ${listed(statuses.map((s) => STATUS_WORDS[s]), "or")}`;
  const parts = [head];
  const severities = SEVERITIES.filter((s) => filter.severity?.includes(s));
  if (severities.length > 0 && severities.length < SEVERITIES.length) parts.push(`of severity ${listed(severities, "or")}`);
  if (filter.check_id) parts.push(`of the check ${filter.check_id}`);
  if (filter.series_id) parts.push("of one series");
  if (filter.asset) parts.push(`of assets under ${filter.asset}`);
  if (filter.source) parts.push("of one source");
  const window = scope.window ?? null;
  if (!window) parts.push("of any time");
  else parts.push("last_days" in window ? `of ${windowWords(window, resolved)}` : `from ${windowWords(window)}`);
  return `${parts.join(", ")}.`;
}

function overviewText(scope: OverviewScope): string {
  const parts = [`The workspace's overview of ${daysWords(scope.days ?? DEFAULT_LAST_DAYS)}`];
  if (scope.asset) parts.push(`assets under ${scope.asset}`);
  if (scope.source) parts.push("one source");
  return `${parts.join(", ")}.`;
}

/** What a report share shows, whatever the report. */
export const REPORT_TEXT = "The report with its issues, each as PDF and CSV.";

/** The sentence that says what a share shows: of the scope a dialog is about to send, of the
 * stored scope in the inventory, and of the reader's banner, where `window` is the scope's
 * window as the door resolved it. Times are local, with the zone named. */
export function scopeText(resourceType: ResourceType, scope: ShareScope, window?: ResolvedWindow | null): string {
  if (resourceType === "series") return seriesText(scope as SeriesScope, window);
  if (resourceType === "findings") return findingsText(scope as FindingsScope, window);
  if (resourceType === "report") return REPORT_TEXT;
  return overviewText(scope as OverviewScope);
}

/** What is shared, as a name in a list of shares: the series' name, "Findings", "Overview", or
 * "Report" with the report's name. */
export function resourceWords(resourceType: ResourceType, name: string | null | undefined): string {
  if (resourceType === "series") return name || "A series";
  if (resourceType === "report") return name ? `Report: ${name}` : "Report";
  return resourceType === "findings" ? "Findings" : "Overview";
}

/** What is shared, as the heading and the title of the page that reads it: a report goes by
 * its name alone there. */
export function sharedHeading(resourceType: ResourceType, name: string | null | undefined): string {
  return resourceType === "report" ? name || "A report" : resourceWords(resourceType, name);
}

/** The dialog's heading. */
export function shareHeading(resourceType: ResourceType, name: string | null | undefined): string {
  if (resourceType === "series") return `Share ${name || "this series"}`;
  if (resourceType === "report") return `Share ${name || "this report"}`;
  return resourceType === "findings" ? "Share these findings" : "Share the overview";
}

/** To whom a share goes: the name, or "Link". */
export function subjectWords(share: Pick<Share, "subject" | "has_password">): string {
  if (share.subject.type === "link") return share.has_password ? "Link with a password" : "Link";
  const name = share.subject.name ?? "Somebody who is gone";
  return share.subject.type === "team" ? `Team ${name}` : name;
}

const STATE_WORDS: Record<ShareState, string> = {
  active: "active",
  expired: "expired",
  revoked: "revoked",
  resource_deleted: "series deleted",
};

/** A share's state in words; what was deleted is named by the share's type. */
export function stateWords(state: ShareState, resourceType?: ResourceType): string {
  if (state === "resource_deleted" && resourceType === "report") return "report deleted";
  return STATE_WORDS[state] ?? state;
}

/** "expires 2026-…" or "no expiry". */
export function expiryWords(expiresAt: string | null): string {
  return expiresAt ? `expires ${formatLocalTime(expiresAt)}` : "no expiry";
}

/** The question before a revocation. */
export function revokeQuestion(share: Share): string {
  if (share.subject.type !== "link") return `Stop sharing with ${share.subject.name ?? "them"}?`;
  if (share.label) return `Revoke the link "${share.label}"? Whoever has it can no longer open it.`;
  return `Revoke the link that ${share.expires_at ? `expires ${formatLocalTime(share.expires_at)}` : "has no expiry"}? Whoever has it can no longer open it.`;
}

// ---- the scope a page turns into ----

export type WindowChoice = "screen" | "days" | "all";

/** The number of days a field holds: 1 to 3650, or null. */
export function daysOfText(text: string): number | null {
  if (!/^\d{1,4}$/.test(text.trim())) return null;
  const days = Number(text.trim());
  return days >= 1 && days <= MAX_LAST_DAYS ? days : null;
}

/** The window of a choice; null when the choice cannot be made yet (no chart on screen, days
 * out of range). `{ window: null }` is "everything". */
export function windowOfChoice(choice: WindowChoice, daysText: string, onScreen: Range | null): { window: ScopeWindow } | null {
  if (choice === "all") return { window: null };
  if (choice === "days") {
    const days = daysOfText(daysText);
    return days === null ? null : { window: { last_days: days } };
  }
  if (!onScreen || !(onScreen.to > onScreen.from)) return null;
  return { window: { from_ns: Math.round(onScreen.from), to_ns: Math.round(onScreen.to) } };
}

/** The filter of a findings share from the inbox's search: status, severity and check. The
 * status is always named, so the share says what the list showed when it was made. */
export function findingsFilterOf(search: InboxSearch): FindingsFilter {
  const filter: FindingsFilter = {};
  const statuses = statusesOf(search);
  filter.status = statuses.length === STATUSES.length ? "all" : statuses;
  const severities = severitiesOf(search);
  if (severities.length > 0) filter.severity = severities;
  if (search.check_id) filter.check_id = search.check_id;
  return filter;
}

const NOT_CARRIED: [keyof InboxSearch, string][] = [
  ["dimension", "the dimension"],
  ["assignee", "the assignee"],
  ["feedback", "the feedback"],
  ["q", "the search text"],
  ["open", "the open group"],
];

/** The inbox's filters a share cannot carry, by name; the grouping alone is no filter. */
export function notCarried(search: InboxSearch): string[] {
  return NOT_CARRIED.filter(([key]) => search[key] !== undefined).map(([, words]) => words);
}

/** The scope of an overview share from the page's search. */
export function overviewScopeOf(search: OverviewSearch): OverviewScope {
  const scope: OverviewScope = { days: daysOf(search) };
  if (search.asset) scope.asset = search.asset;
  if (search.source) scope.source = search.source;
  return scope;
}

// ---- expiry ----

export type ExpiryChoice = "none" | "1" | "7" | "30" | "90" | "custom";
export const EXPIRY_CHOICES: Record<"link" | "grant", { choices: ExpiryChoice[]; initial: ExpiryChoice }> = {
  // A link always expires; a grant need not.
  link: { choices: ["1", "7", "30", "90", "custom"], initial: "30" },
  grant: { choices: ["none", "7", "30", "90", "custom"], initial: "none" },
};
export const EXPIRY_LABELS: Record<ExpiryChoice, string> = {
  none: "No expiry",
  "1": "In 1 day",
  "7": "In 7 days",
  "30": "In 30 days",
  "90": "In 90 days",
  custom: "At a date and time",
};
const DAY_MS = 86_400_000;

/** The expiry of a choice as an ISO instant (null: none); `local` is a `datetime-local` value
 * for "custom" and must lie in the future. */
export function expiryOf(choice: ExpiryChoice, local: string, now: Date = new Date()): { iso: string | null; error: string | null } {
  if (choice === "none") return { iso: null, error: null };
  if (choice !== "custom") return { iso: new Date(now.getTime() + Number(choice) * DAY_MS).toISOString(), error: null };
  const at = new Date(local);
  if (local.trim() === "" || Number.isNaN(at.getTime())) return { iso: null, error: "Enter a date and time." };
  if (at.getTime() <= now.getTime()) return { iso: null, error: "The expiry must lie in the future." };
  return { iso: at.toISOString(), error: null };
}

/** Why a password cannot be used, or null. */
export function passwordError(password: string): string | null {
  if (password === "") return null;
  return password.length < PASSWORD_MIN || password.length > PASSWORD_MAX ? `${PASSWORD_MIN} to ${PASSWORD_MAX} characters.` : null;
}

// ---- refusals ----

/** The `detail` code of a refused share request, or null. */
export function shareErrorCode(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null;
  const detail = (error.body as { detail?: unknown } | null)?.detail;
  return typeof detail === "string" ? detail : null;
}

/** The server's message for the field it refused (`invalid_expiry`, `invalid_password`,
 * `invalid_scope`, `invalid_label`), with the field's name. */
export function shareFieldError(error: unknown): { field: string; message: string } | null {
  if (!(error instanceof ApiError)) return null;
  const errors = (error.body as { errors?: unknown } | null)?.errors;
  const first: unknown = Array.isArray(errors) ? errors[0] : null;
  if (!first || typeof first !== "object") return null;
  const { field, message } = first as { field?: unknown; message?: unknown };
  return typeof field === "string" ? { field, message: typeof message === "string" && message ? message : "not accepted" } : null;
}

/** A refusal's code in words; `name` is who the share was for. */
export function shareErrorText(code: string | null, name?: string | null): string {
  switch (code) {
    case "already_shared":
      return `${name || "This person or team"} already has this.`;
    case "links_disabled":
      return "Links are not available in this workspace: they are switched off for it.";
    case "links_unavailable":
      return "Links are not available in this workspace: the server is not set up for them.";
    case "unknown_subject":
      return "That person or team can no longer be picked. Pick again.";
    case "invalid_expiry":
      return "The expiry was not accepted.";
    case "invalid_password":
      return "The password was not accepted.";
    case "invalid_scope":
      return "What to share was not accepted.";
    case "invalid_label":
      return `The note can have at most ${LABEL_MAX} characters.`;
    case "role_not_supported":
      return "Shares can only be viewed.";
    case "ended":
      return "This share has ended.";
    case "rate_limited":
      return "Too many requests. Try again in a minute.";
    case "not allowed to manage":
      return "Only admins of this workspace share from it.";
    default:
      return code || "The request failed.";
  }
}

/** A failed share request in words: the code's sentence, else the error's own message. */
export function shareFailure(error: unknown, name?: string | null): string {
  const code = shareErrorCode(error);
  if (code) return shareErrorText(code, name);
  return error instanceof Error ? error.message : "The request failed.";
}

/** What a door's refusal means for the page that reads through it. */
export type DoorRefusal =
  | { kind: "password"; wrong: boolean }
  | { kind: "limited"; seconds: number | null }
  | { kind: "dead" }
  | { kind: "error"; message: string };

/** Sort a failed door request: the password form, a rate limit, the one refusal page (every
 * other answer of the door), or a failure that is not the door's answer at all. */
export function doorRefusal(error: unknown): DoorRefusal {
  if (!(error instanceof ApiError)) return { kind: "error", message: error instanceof Error ? error.message : "The request failed." };
  if (error.status === 401) {
    const code = shareErrorCode(error);
    if (code === "password_required" || code === "password_wrong") return { kind: "password", wrong: code === "password_wrong" };
    return { kind: "dead" };
  }
  if (error.status === 429) return { kind: "limited", seconds: error.retryAfter };
  if (error.status >= 500) return { kind: "error", message: error.message };
  return { kind: "dead" };
}

export const DEAD_LINK = "This link does not work. It may have expired or been revoked.";

/** "Try again in 42 seconds." */
export function retryWords(seconds: number | null): string {
  if (seconds === null) return "Too many attempts. Try again in a minute.";
  return `Too many attempts. Try again in ${seconds} ${seconds === 1 ? "second" : "seconds"}.`;
}

// ---- the reader's chart ----

/** `range` moved or cut so that it lies inside `limit`: a range as wide as the limit or wider
 * becomes the limit, one that sticks out keeps its width and moves in. A reader's chart asks
 * for nothing outside what its share shows. */
export function clampRange(range: Range, limit: Range): Range {
  const span = range.to - range.from;
  if (span >= limit.to - limit.from) return limit;
  if (range.from < limit.from) return { from: limit.from, to: limit.from + span };
  if (range.to > limit.to) return { from: limit.to - span, to: limit.to };
  return range;
}
