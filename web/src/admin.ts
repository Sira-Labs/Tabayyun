// The admin API (spec 014): org, members, invitations, teams, workspaces and the audit log.
// Every call needs a passkey sign-in from the last 12 hours; `isPasskeyRequired` recognises
// the answer when it is missing.
import { ApiError, apiBlob, apiGet, apiSend } from "./api";
import { fileNameOf } from "./download";
import type { WorkspaceRole } from "./workspace";

export type OrgRole = "owner" | "admin" | "member";
/** A user as the admin API names them. `kind` is `service` for a service account (spec 087),
 * which is no person and has no email (an empty string). */
export type Person = { user_id: string; email: string; display_name: string; kind?: "person" | "service" };

/** Whether the user is a service account. */
export const isServiceAccount = (person: Pick<Person, "kind">): boolean => person.kind === "service";

/** How a user is named in a list: a person by their email, a service account by its name. */
export function personLabel(person: Person): string {
  return isServiceAccount(person) ? `${person.display_name} (service account)` : person.email;
}

export type AdminOrg = { id: string; name: string; created_at: string; role: OrgRole };
export type Member = Person & { role: OrgRole; joined_at: string; disabled: boolean };
export type MemberPage = { items: Member[]; next: string | null };

export type InvitationStatus = "pending" | "accepted" | "revoked" | "expired";
export type Invitation = {
  id: string;
  email: string;
  org_role: OrgRole;
  workspace: { id: string; name: string } | null;
  workspace_role: WorkspaceRole | null;
  invited_by: Person | null;
  created_at: string;
  expires_at: string;
  status: InvitationStatus;
  email_status: "not_configured" | "queued" | "sent" | "failed";
  email_error: string | null;
};
export type InvitationIn = {
  email: string;
  org_role: "admin" | "member";
  workspace_id?: string;
  workspace_role?: WorkspaceRole;
};

export type Team = {
  id: string;
  name: string;
  members: Person[];
  workspaces: { workspace_id: string; name: string; role: WorkspaceRole }[];
};

export type AdminWorkspace = {
  id: string;
  name: string;
  timezone: string;
  created_at: string;
  role: WorkspaceRole;
  /** Whether link shares work in the workspace (spec 040). */
  public_links?: boolean;
};
export type Access = {
  members: (Person & { role: WorkspaceRole })[];
  teams: { team_id: string; name: string; role: WorkspaceRole }[];
  org_admins: (Person & { role: OrgRole })[];
};

export type AuditEvent = {
  id: string;
  created_at: string;
  actor: Person | null;
  action: string;
  target_type: string;
  target_id: string;
  workspace_id: string | null;
  details: Record<string, unknown>;
  ip_address: string | null;
};
export type AuditPage = { items: AuditEvent[]; next: string | null };

/** A recorded access review (spec 094): who signed which export off, when, with which note. */
export type Attestation = { id: string; created_at: string; actor: Person | null; sha256: string; note: string };
/** An access-review export as the browser holds it: the file and the hash the server gave it. */
export type AccessReviewFile = { blob: Blob; name: string; sha256: string };
/** The longest note of a sign-off. */
export const ATTESTATION_NOTE_MAX = 2000;

export const ORG_ROLES: OrgRole[] = ["owner", "admin", "member"];
export const WORKSPACE_ROLES: WorkspaceRole[] = ["admin", "editor", "viewer"];
export const ORG_ADMIN_ROLES = new Set<string>(["owner", "admin"]);
/** The workspace every install starts with (spec 001); it cannot be deleted. */
export { DEFAULT_WORKSPACE_ID } from "./workspace";

/** Whether the server asked for a fresh passkey sign-in (403 `second-factor-required`). */
export function isPasskeyRequired(error: unknown): boolean {
  return error instanceof ApiError && error.status === 403 && error.message === "second-factor-required";
}

/** Readable text for the codes admin routes answer with. */
export const ERROR_TEXT: Record<string, string> = {
  last_owner: "The organisation needs at least one owner. Make someone else owner first.",
  forbidden: "Your role does not allow this.",
  name_taken: "That name is already in use.",
  invalid_name: "Names are 1 to 100 characters.",
  invalid_timezone: "Use a time zone name such as Europe/Berlin.",
  invalid_email: "That does not look like an email address.",
  already_member: "That person is already a member.",
  invitation_pending: "There is already an open invitation for this email; resend it instead.",
  not_pending: "That invitation is no longer open.",
  default_workspace: "The default workspace cannot be deleted.",
  workspace_not_empty: "The workspace still holds data; it can only be deleted when empty.",
  "second-factor-required": "Sign in with a passkey again: admin actions need one from the last 12 hours.",
  "not found": "It no longer exists, or you cannot see it.",
  service_account: "A service account's role is changed, and the account deleted, under API tokens.",
  unknown_export: "That export is not known any more (a sign-off needs one from the last 30 days). Download the CSV again.",
  rate_limited: "Too many changes in a short time. Wait a little and try again; invitations allow 50 an hour.",
};

/** A user-facing message for a failed admin call. */
export function adminErrorText(error: unknown): string {
  if (error instanceof ApiError) return ERROR_TEXT[error.message] ?? error.message;
  return error instanceof Error ? error.message : String(error);
}

function q(params: Record<string, string | number | undefined | null>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value !== undefined && value !== null && value !== "") search.set(key, String(value));
  const s = search.toString();
  return s ? `?${s}` : "";
}

const id = encodeURIComponent;

export const adminApi = {
  org: () => apiGet<AdminOrg>("/api/admin/org"),
  renameOrg: (name: string) => apiSend<AdminOrg>("PATCH", "/api/admin/org", { name }),

  members: (params: { q?: string; cursor?: string | null; limit?: number } = {}) =>
    apiGet<MemberPage>(`/api/admin/members${q(params)}`),
  setMemberRole: (userId: string, role: OrgRole) => apiSend<Member>("PATCH", `/api/admin/members/${id(userId)}`, { role }),
  removeMember: (userId: string) => apiSend<void>("DELETE", `/api/admin/members/${id(userId)}`),

  invitations: (status: "pending" | "all" = "pending") => apiGet<Invitation[]>(`/api/admin/invitations${q({ status })}`),
  invite: (body: InvitationIn) => apiSend<Invitation>("POST", "/api/admin/invitations", body),
  resendInvitation: (invitationId: string) => apiSend<Invitation>("POST", `/api/admin/invitations/${id(invitationId)}/resend`),
  revokeInvitation: (invitationId: string) => apiSend<void>("DELETE", `/api/admin/invitations/${id(invitationId)}`),

  teams: () => apiGet<Team[]>("/api/admin/teams"),
  createTeam: (name: string) => apiSend<Team>("POST", "/api/admin/teams", { name }),
  renameTeam: (teamId: string, name: string) => apiSend<Team>("PATCH", `/api/admin/teams/${id(teamId)}`, { name }),
  deleteTeam: (teamId: string) => apiSend<void>("DELETE", `/api/admin/teams/${id(teamId)}`),
  addTeamMember: (teamId: string, userId: string) => apiSend<void>("PUT", `/api/admin/teams/${id(teamId)}/members/${id(userId)}`),
  removeTeamMember: (teamId: string, userId: string) =>
    apiSend<void>("DELETE", `/api/admin/teams/${id(teamId)}/members/${id(userId)}`),

  workspaces: () => apiGet<AdminWorkspace[]>("/api/admin/workspaces"),
  createWorkspace: (name: string, timezone: string) =>
    apiSend<AdminWorkspace>("POST", "/api/admin/workspaces", { name, timezone }),
  updateWorkspace: (workspaceId: string, body: { name?: string; timezone?: string; public_links?: boolean }) =>
    apiSend<AdminWorkspace>("PATCH", `/api/admin/workspaces/${id(workspaceId)}`, body),
  deleteWorkspace: (workspaceId: string) => apiSend<void>("DELETE", `/api/admin/workspaces/${id(workspaceId)}`),
  access: (workspaceId: string) => apiGet<Access>(`/api/admin/workspaces/${id(workspaceId)}/access`),
  setWorkspaceMember: (workspaceId: string, userId: string, role: WorkspaceRole) =>
    apiSend<void>("PUT", `/api/admin/workspaces/${id(workspaceId)}/members/${id(userId)}`, { role }),
  removeWorkspaceMember: (workspaceId: string, userId: string) =>
    apiSend<void>("DELETE", `/api/admin/workspaces/${id(workspaceId)}/members/${id(userId)}`),
  setWorkspaceTeam: (workspaceId: string, teamId: string, role: WorkspaceRole) =>
    apiSend<void>("PUT", `/api/admin/workspaces/${id(workspaceId)}/teams/${id(teamId)}`, { role }),
  removeWorkspaceTeam: (workspaceId: string, teamId: string) =>
    apiSend<void>("DELETE", `/api/admin/workspaces/${id(workspaceId)}/teams/${id(teamId)}`),

  audit: (params: { workspace_id?: string; action?: string; before?: string | null } = {}) =>
    apiGet<AuditPage>(`/api/admin/audit${q({ ...params, limit: 50 })}`),

  /** The access list as CSV (spec 094), with the SHA-256 the server names for it. */
  accessReviewCsv: async (): Promise<AccessReviewFile> => {
    const { blob, headers } = await apiBlob("/api/admin/access-review?format=csv");
    const sha256 = headers.get("X-Tabayyun-Content-SHA256") ?? "";
    if (!/^[0-9a-f]{64}$/.test(sha256)) throw new Error("The export came without its hash; nothing was saved.");
    return { blob, name: fileNameOf(headers, "tabayyun-access-review.csv"), sha256 };
  },
  attestations: () => apiGet<Attestation[]>("/api/admin/access-review/attestations"),
  attest: (sha256: string, note: string) =>
    apiSend<Attestation>("POST", "/api/admin/access-review/attestations", { sha256, note }),
};
