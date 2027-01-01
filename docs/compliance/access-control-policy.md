# Access control policy

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A template for
> an operator of a Tabayyun installation: it becomes a policy when your organisation fills in
> the marked fields and approves it. It is not a SOC 2 report and not legal advice, and no
> examination of Tabayyun or of an installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Policy owner | `<<operator: role and name>>` |
| Approved by, on; next review | `<<operator: name, dates>>` |
| Who may approve a new member | `<<operator: role>>` |
| Who may approve an org admin or owner | `<<operator: role>>` |
| Leaver deadline (access removed within) | `<<operator: e.g. one working day>>` |
| Longest life of an API token | `<<operator: days; TABAYYUN_API_TOKEN_MAX_DAYS>>` |
| Longest life of a share link | `<<operator: e.g. 90d; TABAYYUN_SHARE_LINK_MAX_TTL>>` |
| Are public share links allowed | `<<operator: yes or no, per workspace>>` |
| Access review cadence and reviewer | `<<operator: quarterly; name>>` |
| Second factor at the identity provider | `<<operator: required for all users, since date>>` |

## Purpose

Only people and programs that need access to the installation have it, with the least role
that does the job, and that stays true as people join, move and leave.

## Scope

Every way into the Tabayyun installation: people signing in through the identity provider,
service accounts with API tokens, share links and grants, embed keys, the Arrow Flight
service, and the operator's own access to the host, the database and the secrets.

## Rules

### What Tabayyun does

1. **Sign-in is delegated** to an OpenID Connect identity provider (Authorization Code with
   PKCE). Tabayyun stores no password. Sessions are server-side, with an idle timeout of
   12 hours and an absolute life of 30 days by default (`api/src/tabayyun/auth/oidc.py`,
   `api/src/tabayyun/auth/store.py`, `TABAYYUN_SESSION_IDLE`, `TABAYYUN_SESSION_ABSOLUTE`,
   `docs/adr/0006-identity-provider-keycloak-or-zitadel.md`).
2. **A person gets access by invitation.** An org admin invites an email address with an
   org role and optionally a workspace role; the invitation expires
   (`TABAYYUN_INVITATION_TTL`, 14 days by default) and takes effect when that verified
   email signs in. A sign-in without an invitation creates a user without any access
   (`api/src/tabayyun/services/admin/invitations.py`,
   `api/tests/db/test_accept_invitations.py`).
3. **Roles.** In an org: owner, admin, member. In a workspace: admin, editor, viewer, held
   directly or through a team; org owners and admins act as admin in every workspace.
   Roles are read on every request, so a change applies at once
   (`api/src/tabayyun/authz/roles.py`, `docs/architecture/04-authz-and-sharing.md`).
4. **Admin routes need a fresh passkey sign-in** (12 hours by default,
   `TABAYYUN_PASSKEY_FRESH`) on top of the role, and no API token reaches them
   (`api/src/tabayyun/routers/admin.py`, `api/tests/db/test_admin_gate.py`,
   `api/tests/db/test_api_tokens.py`).
5. **Removing a member** removes their grants in the org and ends their sessions in it
   (`api/src/tabayyun/services/admin/members.py`, `api/tests/db/test_admin_members.py`).
   The org always keeps at least one owner.
6. **Programs use service accounts.** A service account belongs to one workspace as viewer
   or editor, never admin. Its tokens are random, shown once, stored as a keyed hash,
   always expire (90 days by default) and can be revoked; what a token did is in the audit
   log under its account (`docs/adr/0034-api-tokens-act-as-service-accounts.md`,
   `api/src/tabayyun/services/api_tokens.py`).
7. **Shares** give read access to one thing without a role: to a user, a team, or whoever
   holds a link. A share's scope is fixed when it is made; a link always expires, can carry
   a password and can be revoked; a workspace can switch links off; every link view is an
   audit event (`docs/adr/0020-shares-have-their-own-door.md`,
   `api/src/tabayyun/services/shares.py`, `api/tests/db/test_shares.py`).
8. **Embed keys** sign short-lived tokens for a chart inside another site, for named
   origins only (`docs/adr/0035-embeds-are-server-rendered-frames-signed-with-a-workspace-key.md`).
9. **The database enforces the tenant boundary.** The application's login does not own the
   tables and cannot bypass row-level security; production refuses to start with a login
   that can (`api/tests/db/test_app_role.py`, `api/src/tabayyun/db/roles.py`).
10. **The access list can be exported and its review recorded**
    (`GET /api/admin/access-review`, `POST /api/admin/access-review/attestations`;
    `api/src/tabayyun/services/admin/access_review.py`,
    `api/tests/db/test_access_review.py`).

### What the operator adds

1. **Approval before access.** A request for access names the person, the role and the
   reason, and is approved by the role in the table above before an admin sends the
   invitation. Keep the request; the invitation and the join are in the audit log
   (`invitation.created`, `member.joined`).
2. **Least role.** Members are viewers unless they need to change something. Org admin and
   owner are for the few who manage access. `<<operator: number of owners, at least two>>`
3. **Joiners, movers, leavers.** On a change of job, adjust the roles; on leaving, remove
   the member in Tabayyun and disable the account at the identity provider within the
   deadline above. Removing the member is what ends their access in Tabayyun; disabling
   the identity alone stops new sign-ins.
4. **Second factor** for every user at the identity provider. Tabayyun does not enforce
   one outside its admin routes.
5. **Tokens and keys.** One service account per integration; the shortest expiry the
   integration allows; a token is stored in a secret manager, never in a repository or a
   ticket; revoke on suspicion and when the integration ends.
6. **Share links.** Decide per workspace whether links are allowed at all. Prefer grants to
   named users. Links to people outside the organisation carry a password and the shortest
   useful expiry.
7. **Privileged access to the host**: the database owner login, the secrets
   (`TABAYYUN_SESSION_SECRET`, `TABAYYUN_MASTER_KEY`), the identity provider's admin
   console and the container host are limited to named operators, with their own second
   factor, and are part of the access review although Tabayyun's export cannot list them.
   `<<operator: who, where recorded>>`
8. **Review access every quarter** with `docs/compliance/access-review-procedure.md`.

## Roles

| Role | Responsibility |
|---|---|
| Policy owner `<<operator>>` | This policy, the approval rules, exceptions |
| Org owner, org admins | Invitations, roles, removal, the quarterly review |
| Workspace admins | Service accounts, tokens, shares, embed keys of their workspace |
| Installation operator | Host, database logins, secrets, the identity provider |
| Managers `<<operator>>` | Approving requests, reporting movers and leavers |

## Evidence

- Product: audit events `invitation.*`, `member.*`, `team.*`, `workspace.*`,
  `service_account.*`, `api_token.*`, `share.*`, `embed_key.*`, `auth.*`,
  `access_review.exported`, `access_review.attested` (**Admin** → Audit log); the
  export itself with its SHA-256.
- Operator: access requests and approvals, leaver tickets with times, the identity
  provider's user list and second-factor setting, the list of people with host access.

## Known gaps

- No second factor is enforced by Tabayyun for ordinary users
  (`docs/security/asvs-l2-self-assessment.md`, G2).
- An org owner can change any role, their own included; there is no second approver in
  the product. The change is logged.
- An admin cannot sign a user out without removing them (G22 of the same document).
- The access-review export lists what Tabayyun knows. Host, database and identity-provider
  access is not in it.

## Review cadence

Yearly, and after any incident that involved an account, a token or a share.
`<<operator: review month>>`
