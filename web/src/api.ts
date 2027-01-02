// Thin fetch wrapper. Session cookie auth; every request carries the CSRF header
// (docs/frontend/02-security-baseline.md). Replaced by the generated OpenAPI client later.
import type { Finding, Page, Run, RunCreated, ScoreRow, Series } from "./types";
import { WORKSPACE_HEADER, currentWorkspaceId, type Workspace } from "./workspace";

const HEADERS = { Accept: "application/json", "X-Tabayyun-Request": "1" };

/** A non-2xx answer; `message` is the server's detail when it sent one, `body` its parsed JSON,
 * `retryAfter` the seconds of its `Retry-After` header (a 429) or null, `requestId` the id the
 * api gave the request (spec 055) or null when the answer came from something in front of it. */
export class ApiError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly body: unknown = null,
    public readonly retryAfter: number | null = null,
    public readonly requestId: string | null = null,
  ) {
    super(message);
  }
}

// What the api accepts and makes as a request id; anything else in the header is not shown.
const REQUEST_ID = /^[A-Za-z0-9._-]{8,64}$/;

/** The id of the request a response answers, from its `X-Request-ID` header, or null. */
export function requestIdOf(res: Response): string | null {
  const id = res.headers.get("X-Request-ID");
  return id !== null && REQUEST_ID.test(id) ? id : null;
}

/** An error's text as it is shown: a server error (5xx) ends with the id of its request, which
 * is what the user can pass on and the operator can search the logs for. Other answers keep
 * the server's text as it is: pages compare it with the api's codes (`no_data`, `folder_taken`),
 * and what a 4xx says is for the user to act on, not for the logs. */
export function shownMessage(status: number, text: string, requestId: string | null): string {
  return status >= 500 && requestId ? `${text} (request ${requestId})` : text;
}

/** What a single request may change (spec 041): more headers, and `anonymous` for a request
 * that is nobody's: it names no workspace, and its 401 is the caller's to handle, not a
 * reason to go to the login page. */
export type RequestOptions = { headers?: Record<string, string>; anonymous?: boolean };

// Called on any 401: the router sends the user to /login with the current path (spec 013).
let onUnauthorized: (() => void) | null = null;

/** Register what happens when the session is missing or expired. */
export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

/** Parsed JSON of a body, or null. */
function parseJson(body: string): unknown {
  try {
    return JSON.parse(body);
  } catch {
    return null;
  }
}

type ValidationItem = { loc?: (string | number)[]; msg?: string };

/** The server's `detail` as one line: a string, or FastAPI's validation list as `field: msg`. */
export function detailText(detail: unknown): string | null {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const parts = (detail as ValidationItem[]).map((item) => {
      const field = item.loc?.filter((p) => p !== "body").join(".");
      return field ? `${field}: ${item.msg ?? "invalid"}` : (item.msg ?? "invalid");
    });
    return parts.length ? parts.join("; ") : null;
  }
  if (detail && typeof detail === "object" && "message" in detail) return String((detail as { message: unknown }).message);
  return licenceText(detail);
}

/** A refusal of the licence (spec 095) as one line: `{code: "licence_required", feature}` or
 * `{code: "licence_limit", limit, allowed, used}`. Kept here, beside the other shapes of
 * `detail`; `licence.ts` reads the same object from an error's `body`. */
function licenceText(detail: unknown): string | null {
  if (!detail || typeof detail !== "object") return null;
  const d = detail as { code?: unknown; feature?: unknown; limit?: unknown; allowed?: unknown; used?: unknown };
  if (d.code === "licence_required" && typeof d.feature === "string") {
    return `${d.feature.replaceAll("_", " ")}: not part of this installation's licence`;
  }
  if (d.code === "licence_limit" && typeof d.allowed === "number" && typeof d.used === "number") {
    const what = d.limit === "max_seats" ? (d.allowed === 1 ? "seat" : "seats") : "series";
    if (d.allowed === 0) return `this installation's licence allows no new ${what} at the moment`;
    return `this installation's licence allows ${d.allowed} ${what}, and ${d.used} are in use`;
  }
  return null;
}

/** Error text from a response body: JSON `detail`, else short plain text; HTML pages keep the status. */
export function errorMessage(body: string, fallback: string): string {
  try {
    return detailText((JSON.parse(body) as { detail?: unknown }).detail) ?? fallback;
  } catch {
    const text = body.trim();
    return text && !text.startsWith("<") ? text.slice(0, 300) : fallback;
  }
}

/** The headers every request carries: CSRF, and the chosen workspace when there is one. */
function baseHeaders(): Record<string, string> {
  const workspace = currentWorkspaceId();
  return workspace ? { ...HEADERS, [WORKSPACE_HEADER]: workspace } : HEADERS;
}

/** The seconds a `Retry-After` header names, or null. */
function retryAfterOf(res: Response): number | null {
  const seconds = Number(res.headers.get("Retry-After") ?? "");
  return Number.isFinite(seconds) && seconds > 0 ? Math.ceil(seconds) : null;
}

/** Fetch with the CSRF and workspace headers; throws ApiError with the server's detail. A 401
 * also triggers the unauthorized handler. An anonymous request carries no workspace and
 * leaves its 401 to the caller. */
async function send(path: string, init: RequestInit = {}, options: RequestOptions = {}): Promise<Response> {
  const base = options.anonymous ? HEADERS : baseHeaders();
  const res = await fetch(path, { credentials: "same-origin", ...init, headers: { ...base, ...init.headers, ...options.headers } });
  if (!res.ok) {
    const body = await res.text();
    if (res.status === 401 && !options.anonymous) onUnauthorized?.();
    const requestId = requestIdOf(res);
    const text = errorMessage(body, `${res.status} ${res.statusText}`.trim());
    throw new ApiError(res.status, shownMessage(res.status, text, requestId), parseJson(body), retryAfterOf(res), requestId);
  }
  return res;
}

/** Fetch JSON; 204 resolves to undefined. */
async function request<T>(path: string, init: RequestInit = {}, options: RequestOptions = {}): Promise<T> {
  const res = await send(path, init, options);
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

/** GET a file (a CSV export) in the chosen workspace, with the response's headers. With
 * `options` it is a file behind another door: a share link's, anonymous and with its password. */
export async function apiBlob(path: string, options?: RequestOptions): Promise<{ blob: Blob; headers: Headers }> {
  const res = await send(path, { headers: { Accept: "*/*" } }, options);
  return { blob: await res.blob(), headers: res.headers };
}

/** GET a JSON resource. */
export function apiGet<T>(path: string, options?: RequestOptions): Promise<T> {
  return request<T>(path, {}, options);
}

/** Send a JSON body with an unsafe method. */
export function apiSend<T>(method: "POST" | "PUT" | "PATCH" | "DELETE", path: string, body?: unknown, options?: RequestOptions): Promise<T> {
  return request<T>(
    path,
    {
      method,
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    },
    options,
  );
}

/** Query string from the defined parameters, with a leading `?` or empty. */
function query(params: Record<string, string | number | undefined>): string {
  const q = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value !== undefined) q.set(key, String(value));
  const s = q.toString();
  return s ? `?${s}` : "";
}

// Upper bound on pages followed for one list, so a server bug cannot loop the client forever.
const MAX_PAGES = 50;

/** Every item of a keyset-paginated list, following `next_cursor`. */
export async function allPages<T>(url: (cursor?: string) => string): Promise<Page<T>> {
  const items: T[] = [];
  let cursor: string | undefined;
  for (let i = 0; i < MAX_PAGES; i++) {
    const page = await apiGet<Page<T>>(url(cursor));
    items.push(...page.items);
    if (!page.next_cursor) return { items, next_cursor: null };
    cursor = page.next_cursor;
  }
  return { items, next_cursor: cursor ?? null };
}

export const api = {
  createRun: (form: FormData) => request<RunCreated>("/api/runs", { method: "POST", body: form }),
  getRun: (id: string) => apiGet<Run>(`/api/runs/${encodeURIComponent(id)}`),
  listRuns: (cursor?: string, limit = 25) => apiGet<Page<Run>>(`/api/runs${query({ cursor, limit })}`),
  listRunFindings: (runId: string) =>
    allPages<Finding>((cursor) => `/api/findings${query({ run_id: runId, status: "all", limit: 500, cursor })}`),
  getSeries: (id: string) => apiGet<Series>(`/api/series/${encodeURIComponent(id)}`),
  listWorkspaces: () => apiGet<Workspace[]>("/api/workspaces"),
  runScores: (seriesId: string, runId: string) =>
    apiGet<Page<ScoreRow>>(`/api/series/${encodeURIComponent(seriesId)}/scores${query({ run_id: runId, limit: 10 })}`),
};
