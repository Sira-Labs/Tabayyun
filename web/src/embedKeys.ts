// Embed keys of a workspace (spec 088, ADR-0035): the API's shapes, its calls and the words
// for its codes. A key's secret is in one answer, the one that creates the key; the page that
// shows it keeps it in component state only, never in the query cache, in storage or in a URL.
import { ERROR_TEXT } from "./admin";
import { ApiError, apiGet, apiSend } from "./api";

export type EmbedKey = {
  id: string;
  name: string;
  /** The origins whose pages may put this key's charts in an iframe. */
  origins: string[];
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
};
/** The answer that creates a key: the only one that holds its secret. */
export type CreatedEmbedKey = EmbedKey & { secret: string };

export const MAX_ORIGINS = 10;
export const MAX_LIVE_KEYS = 20;

const id = encodeURIComponent;

export const embedKeysApi = {
  list: () => apiGet<{ items: EmbedKey[] }>("/api/embed-keys"),
  create: (body: { name: string; origins: string[] }) => apiSend<CreatedEmbedKey>("POST", "/api/embed-keys", body),
  update: (keyId: string, body: { name?: string; origins?: string[] }) => apiSend<EmbedKey>("PATCH", `/api/embed-keys/${id(keyId)}`, body),
  revoke: (keyId: string) => apiSend<void>("DELETE", `/api/embed-keys/${id(keyId)}`),
};

export const embedKeyKeys = { list: ["embed-keys"] as const };

/** The origins a person typed, one a line or separated by spaces or commas; empty lines go. */
export function parseOrigins(text: string): string[] {
  return text
    .split(/[\s,]+/)
    .map((origin) => origin.trim())
    .filter((origin) => origin !== "");
}

/** The codes of the refused requests, in words. */
export const EMBED_ERROR_TEXT: Record<string, string> = {
  name_taken: "Another embed key of this workspace has that name.",
  invalid_name: "Names are 1 to 100 characters.",
  invalid_origin:
    "An origin is https:// and a host in lower case, with a port if it has one, and nothing after it: no path, no trailing slash, no wildcard. At least one is needed. http:// is accepted for localhost and 127.0.0.1 only.",
  too_many: `The limit is reached: ${MAX_ORIGINS} origins for a key, ${MAX_LIVE_KEYS} keys that are not revoked in a workspace.`,
  embeds_unavailable: "This install has no session secret, so no embed key can be made.",
  token_not_allowed: "An API token cannot do this; sign in as a person.",
  "not allowed to manage": "Only admins of this workspace manage its embed keys.",
};

/** A user-facing message for a failed call of this API. */
export function embedErrorText(error: unknown): string {
  if (error instanceof ApiError) return EMBED_ERROR_TEXT[error.message] ?? ERROR_TEXT[error.message] ?? error.message;
  return error instanceof Error ? error.message : String(error);
}
