// Service accounts and API tokens of a workspace (spec 087, ADR-0034): the API's shapes, its
// calls and the words for its codes. A token is in one answer, the one that issues it; the
// page that shows it keeps it in component state only, never in the query cache, in storage
// or in a URL.
import { ERROR_TEXT } from "./admin";
import { ApiError, apiGet, apiSend } from "./api";

/** The roles a service account and its tokens may have: never admin. */
export type TokenRole = "viewer" | "editor";
export const TOKEN_ROLES: readonly TokenRole[] = ["viewer", "editor"];

export type ServiceAccount = {
  id: string;
  name: string;
  role: TokenRole;
  disabled: boolean;
  created_at: string;
  /** Tokens that can be used now: neither revoked nor expired. */
  tokens: number;
};
export type TokenState = "active" | "expired" | "revoked";
export type ApiToken = {
  id: string;
  name: string;
  role: TokenRole;
  /** The first characters of the token's secret part, to tell tokens apart. */
  prefix: string;
  expires_at: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
  state: TokenState;
};
/** The answer that issues a token: the only one that holds it. */
export type IssuedToken = ApiToken & { token: string };
export type TokenBody = { name: string; role?: TokenRole; expires_in_days?: number };

/** The life a token gets when none is named, and the longest an install allows by default. */
export const DEFAULT_TOKEN_DAYS = 90;
export const MAX_TOKEN_DAYS = 366;

const id = encodeURIComponent;

export const apiTokensApi = {
  accounts: () => apiGet<{ items: ServiceAccount[] }>("/api/service-accounts"),
  createAccount: (body: { name: string; role: TokenRole }) => apiSend<ServiceAccount>("POST", "/api/service-accounts", body),
  updateAccount: (accountId: string, body: { name?: string; role?: TokenRole; disabled?: boolean }) =>
    apiSend<ServiceAccount>("PATCH", `/api/service-accounts/${id(accountId)}`, body),
  deleteAccount: (accountId: string) => apiSend<void>("DELETE", `/api/service-accounts/${id(accountId)}`),
  tokens: (accountId: string) => apiGet<{ items: ApiToken[] }>(`/api/service-accounts/${id(accountId)}/tokens`),
  issue: (accountId: string, body: TokenBody) => apiSend<IssuedToken>("POST", `/api/service-accounts/${id(accountId)}/tokens`, body),
  revoke: (tokenId: string) => apiSend<void>("DELETE", `/api/api-tokens/${id(tokenId)}`),
};

export const apiTokenKeys = {
  accounts: ["service-accounts"] as const,
  tokens: (accountId: string) => ["service-accounts", accountId, "tokens"] as const,
};

/** How a token is named where it is listed: its fixed start and its prefix, never more. */
export function tokenLabel(token: Pick<ApiToken, "prefix">): string {
  return `tby_${token.prefix}…`;
}

/** The codes of the refused requests, in words. */
export const API_TOKEN_ERROR_TEXT: Record<string, string> = {
  name_taken: "Another service account of this workspace has that name.",
  invalid_name: "Names are 1 to 100 characters.",
  invalid_role: "A service account and a token are a viewer or an editor, never an admin.",
  role_above_account: "A token cannot have a higher role than its service account.",
  invalid_expiry: `A token lives at least 1 day and at most as long as this install allows (${MAX_TOKEN_DAYS} days unless it was changed).`,
  account_disabled: "The service account is disabled. Enable it to issue a token.",
  too_many: "The limit is reached: 50 service accounts in a workspace, 20 tokens that are not revoked per account.",
  tokens_unavailable: "This install has no session secret, so no token can be issued.",
  token_not_allowed: "An API token cannot do this; sign in as a person.",
  "not allowed to manage": "Only admins of this workspace manage its API tokens.",
};

/** A user-facing message for a failed call of this API. */
export function apiTokenErrorText(error: unknown): string {
  if (error instanceof ApiError) return API_TOKEN_ERROR_TEXT[error.message] ?? ERROR_TEXT[error.message] ?? error.message;
  return error instanceof Error ? error.message : String(error);
}
