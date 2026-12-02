# Spec 040 — Shares: grants to people and teams, and links

Sprint 12, story S12-1. Depends on:

- spec 007 (roles, `authorize()`, RLS), spec 013 (sessions, `token_hash`), spec 014 (admin
  API, audit events, rate limits),
- specs 026, 029, 032 (series chart and profile, findings list, overview: what a share shows),
- `docs/architecture/04-authz-and-sharing.md`, ADR-0007, ADR-0020 (this spec's decisions).

Packages: `api/src/tabayyun/` (models, migration 0024, `authz/shares.py`,
`services/shares.py`, `routers/shares.py`, `routers/share_view.py`, `jobs/`, settings,
rate limits, admin workspaces), `web/src/pages/admin/Audit.tsx` (one filter), `docs/`.
The share dialog, the link viewer page and the inventory page are S12-2.

## Goal

A workspace admin can let somebody see one thing without making them a member of the
workspace: a series, a fixed findings list, or the overview. The grant goes to a user or a
team of the org, or to a link that works without login. What a share shows is fixed when it
is made (its scope) and cannot be widened by the reader. A link carries a random token of
which only a keyed hash is stored, always expires, can have a password and can be revoked;
an org can switch links off for a workspace. Every creation, change, revocation and link
view is in the audit log. A job closes shares that have expired.

## User story

As a plant operator (persona 3) I send the maintenance contractor a link to the vibration
series of one pump for the last 30 days, so that they see the fault we are talking about
without getting an account or seeing anything else of the plant.

## Interface

### Settings

| Key | Default | Meaning |
|---|---|---|
| `TABAYYUN_SHARE_LINK_TTL` | `30d` | expiry of a link made without one |
| `TABAYYUN_SHARE_LINK_MAX_TTL` | `365d` | the longest expiry a link may have |

### Tables (migration 0024)

`shares` (tenant table with RLS as in 0022)

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | |
| `org_id`, `workspace_id` | uuid FK | tenant columns |
| `resource_type` | text | `series`, `findings`, `overview` (CHECK) |
| `resource_id` | uuid null | the series for `series`; null otherwise (CHECK) |
| `subject_type` | text | `user`, `team`, `link` (CHECK) |
| `subject_id` | uuid null | the user or team; null for `link` (CHECK) |
| `role` | text | `viewer`, `editor` (CHECK); the API accepts `viewer` only (ADR-0020) |
| `scope` | jsonb | see "Scope"; never changed after creation |
| `label` | text null | the admin's note, at most 120 characters |
| `expires_at` | timestamptz null | required for `link` (CHECK) |
| `token_hash` | bytea null | links only; HMAC-SHA256 of the token; set to null when the share ends |
| `password_hash` | text null | links only; `scrypt$n$r$p$salt$hash`, base64; null when the share ends |
| `view_count` | bigint | 0; link views |
| `last_viewed_at` | timestamptz null | |
| `created_by` | uuid FK `users` ON DELETE SET NULL | |
| `created_at`, `updated_at` | timestamptz | |
| `ended_at` | timestamptz null | set by a revocation or by the job |
| `ended_reason` | text null | `revoked`, `expired`, `resource_deleted` (CHECK, with `ended_at`) |

Indexes: unique `token_hash` where not null; unique `(resource_type, resource_id,
subject_type, subject_id)` where `ended_at IS NULL AND subject_type <> 'link'` with nulls
not distinct (one live grant per subject and resource); `(workspace_id, created_at)`;
`(subject_type, subject_id)` where `ended_at IS NULL`.

`workspaces.public_links boolean NOT NULL DEFAULT true`: whether link shares work in the
workspace.

Functions (`SECURITY DEFINER`, executable by the app login only):

- `tabayyun_share_by_token(p_hash bytea) RETURNS TABLE (id uuid, org_id uuid)`: the link
  share with that hash, nothing else about it.
- `tabayyun_expire_shares(p_now timestamptz) RETURNS integer`: ends every live share whose
  `expires_at <= p_now` (`expired`) or whose series is gone (`resource_deleted`), clearing
  `token_hash` and `password_hash`; returns how many.

### Scope

Fixed at creation; validated against the resource; stored as given after normalisation.

| Resource | Scope | Shows |
|---|---|---|
| `series` | `{"layer": "raw" \| "corrected", "window": W}` | the series' summary, chart, profile and findings inside the window, on that layer |
| `findings` | `{"filter": {"series_id"?, "check_id"?, "severity"?, "status"?, "asset"?, "source"?}, "window": W}` | the findings list with exactly that filter |
| `overview` | `{"days": 7 \| 30 \| 90, "asset"?: string, "source"?: uuid}` | the workspace overview with those parameters |

`W` is `null` (no limit), `{"from_ns": int, "to_ns": int}` (`from_ns < to_ns`) or
`{"last_days": 1..3650}` (the days before the moment of reading). Unknown keys are a 422.

### Management API (signed in; workspace admin, i.e. `manage`)

- `POST /api/shares` with `{"resource_type", "resource_id"?, "subject": {"type", "id"?},
  "role"?: "viewer", "scope"?, "label"?, "expires_at"?, "password"?}` → `201` with the
  share. For a link the response also has `token` and `path` (`/share/{token}`): the only
  time the token is shown.
- `GET /api/shares?resource_type=&resource_id=&subject_type=&state=active|ended|all`
  (default `active`) → `{"items": [...], "next": cursor | null}`, newest first, 50 a page.
- `GET /api/shares/{id}` → the share.
- `PATCH /api/shares/{id}` with any of `label`, `expires_at`, `password` (a string sets it,
  `null` removes it; links only) → the share. The scope, subject and resource never change.
- `DELETE /api/shares/{id}` → `204`; the share ends as `revoked`. Again on an ended share:
  `204`, nothing changes.

A share in the API: `id`, `resource_type`, `resource_id`, `resource_name`, `subject`
(`{"type", "id", "name"}`), `role`, `scope`, `label`, `expires_at`, `has_password`,
`view_count`, `last_viewed_at`, `created_by` (`{"id", "name"}` or null), `created_at`,
`updated_at`, `state` (`active`, `expired`, `revoked`, `resource_deleted`), `ended_at`.
Never the token hash or the password hash.

`PATCH /api/admin/workspaces/{id}` accepts `public_links: boolean`; the workspace in the
admin API shows it.

### Reading a share

Two doors to the same read-only routes; `{door}` is `/api/share/{token}` (no login) or
`/api/shared/{share_id}` (signed in; the caller is the share's user or a member of its team).

- `GET {door}` → `{"resource_type", "resource_name", "scope", "role", "expires_at",
  "workspace": name, "window": {"from_ns", "to_ns"} | null}` (`window` is the scope's,
  resolved now). For a link this call counts as the view.
- `series` shares: `GET {door}/series` (as `GET /api/series/{id}`, without `source_id`
  and `metadata`), `GET {door}/chart?
  from=&to=&width_px=` (as the series chart, on the scope's layer), `GET {door}/profile`,
  `GET {door}/findings?cursor=&limit=`.
- `findings` shares: `GET {door}/findings?cursor=&limit=`.
- `overview` shares: `GET {door}/overview`.

`GET /api/shared-with-me` (signed in) → `{"items": [{"id", "resource_type",
"resource_name", "workspace", "scope", "role", "expires_at", "via": "user" | "team",
"team"?: name}]}`: the caller's live grants, directly or through a team.

A link with a password is read with the header `X-Tabayyun-Share-Password`, whose value
is the password as percent-encoded UTF-8 (`encodeURIComponent`); a password of plain ASCII
without `%` is its own encoding.

### Job

`tabayyun.expire_shares` on the maintenance queue, periodic every 15 minutes, calls
`tabayyun_expire_shares(now)`.

### Rate limits

| Bucket | Limit | Key |
|---|---|---|
| `share.view` | 120 / minute | IP |
| `share.token` | 600 / minute | the share |
| `share.password` | 10 / minute | the share and the IP; counted on wrong or missing passwords |
| `share.write` | 60 / minute | user |

## Behaviour

1. **Creating.** The resource must be in the caller's workspace (`404` otherwise). A `user`
   subject must be an active member of the org, a `team` one of its teams (`422`
   `unknown_subject`). `role` other than `viewer` is a `422` `role_not_supported`. A link
   needs no `subject.id`, gets `TABAYYUN_SHARE_LINK_TTL` when no `expires_at` is given, and
   an `expires_at` in the past or beyond `TABAYYUN_SHARE_LINK_MAX_TTL` is a `422`. A grant
   may have no expiry. A second live grant for the same subject and resource is a `409`
   `already_shared`. A link in a workspace with `public_links = false` is a `409`
   `links_disabled`. A password has 8 to 200 characters, none of them a control character
   (`422`).
2. **The token** is 32 bytes from the OS random source, base64url. The table holds
   `HMAC-SHA256(TABAYYUN_SESSION_SECRET, token)`; the token itself is in the `201` response
   and nowhere else, not in logs and not in audit events.
3. **Resolving a link.** The hash of the presented token is looked up with
   `tabayyun_share_by_token`; the share is then read inside its org's row-level security.
   A token that is unknown, malformed, ended, expired (`expires_at <= now`, whether or not
   the job has run), of a workspace with `public_links = false`, or of a series that is
   gone answers `404` `{"detail": "share not found"}`: one answer for all of them.
4. **Password.** For a link with a password, a missing header is `401`
   `password_required` and a wrong one `401` `password_wrong`, both counted in
   `share.password`; over the limit `429`. The comparison is constant-time and the hash is
   computed off the event loop.
5. **Resolving a grant.** `/api/shared/{share_id}`: the share must be live, in the caller's
   org, and its subject the caller or one of the caller's teams; otherwise `404`. A
   disabled user has no session. The caller needs no role in the workspace.
6. **What a reader gets** is computed with the share's workspace and its scope and nothing
   from the request except: `width_px`; `from`/`to` of the chart, which are clamped into
   the scope's window (a request outside it is a `422` `outside_scope`); `cursor` and
   `limit` of a findings list. A route of another resource type than the share's is `404`.
   The series routes use the scope's layer; findings are those whose window overlaps the
   scope's window; a `findings` share applies its stored filter and ignores any filter
   parameter.
7. **Responses of the link door** carry `Cache-Control: no-store`, `Referrer-Policy:
   no-referrer` and `X-Robots-Tag: noindex`.
8. **Counting and audit.** `GET /api/share/{token}` adds one to `view_count`, sets
   `last_viewed_at` and writes the audit event `share.viewed` (no actor, IP and user
   agent, `share_id`, resource). The other link routes and the grant door write nothing.
   `share.created`, `share.updated` (changed fields, never a password or its hash; a
   password change is `"password": "set" | "removed"`) and `share.revoked` are written with
   the actor. The job writes no audit event (nobody acted).
9. **Ending.** A revocation or the job sets `ended_at` and `ended_reason` and clears both
   hashes, so an ended link's token can never resolve again. `PATCH` on an ended share is a
   `409` `ended`.
10. **Switching links off.** With `public_links = false` every link of the workspace
    answers `404` and none can be made; grants are untouched. Switching it on again makes
    the live links work again. The change is the audit event `workspace.updated`.
11. **Shares of another org or workspace** are `404` on every management route.

## Acceptance criteria

- [x] A workspace admin makes a link to a series; the token is shown once; the table holds
      only its keyed hash.
- [x] Without login, the link's routes show the series' summary, chart, profile and
      findings inside the scope, on the scope's layer, and nothing else: other series, a
      wider window, other resource types and every `/api/...` route outside the door refuse.
- [x] An unknown, revoked, expired or switched-off link, and one whose series is gone, all
      answer the same `404`.
- [x] A password-protected link needs the header; wrong passwords are rate limited.
- [x] A user and a team member read a grant through `/api/shared/{id}` and see it in
      `/api/shared-with-me` without a role in the workspace; others get `404`.
- [x] `findings` and `overview` shares show exactly their stored filter and parameters.
- [x] Editors and viewers cannot manage shares; another org sees none (RLS, route list).
- [x] Creation, change, revocation and every link view are audit events without secrets.
- [x] `expire_shares` ends expired shares and those of deleted series and clears their
      hashes; it is registered and periodic.
- [x] Migration 0024 goes up and down.

## Test cases

Unit (`api/tests/test_share_scope.py`, `test_share_secrets.py`): scope validation and
normalisation per resource type; window resolution and clamping; token and its hash;
password hash round trip, wrong password, malformed stored hash.

Database (`api/tests/db/test_shares.py`): `create_link_shows_token_once_and_stores_hash`,
`link_reads_series_inside_scope_only`, `link_cannot_widen_the_window`,
`link_routes_of_other_types_are_404`, `link_door_needs_no_session_and_opens_nothing_else`,
`one_404_for_unknown_revoked_expired_disabled_deleted`, `password_required_wrong_right`,
`password_attempts_are_rate_limited`, `view_counts_and_audit`, `grant_to_user_and_team`,
`shared_with_me`, `findings_share_applies_its_filter`, `overview_share_uses_its_
parameters`, `roles_on_management_routes`, `validation_errors`, `already_shared_and_links_
disabled`, `patch_label_expiry_password`, `revoke_is_idempotent_and_clears_hashes`,
`expire_job_ends_expired_and_orphaned`, `public_links_switch`.
`test_migrations.py::test_0024_…`, `test_rls.py` (seed rows, routes, the link door's own
test), `test_jobs.py`, `test_rate_limit_rules.py`.

## Implementation notes

- **The unique index of live grants starts with `workspace_id`** and uses `NULLS NOT
  DISTINCT` (PostgreSQL 15+; the images are 17): `resource_id` is null for findings and
  overview shares, so without the workspace a user could hold one such grant in all.
- **Two more CHECKs**: hashes only on live links, and a live link has its token hash. An
  ended share cannot keep or regain a hash.
- **What a share leaves out.** The series summary has no `source_id` and no `metadata`
  (free form). Findings have no `assignee`, `status_reason`, `first_run_id` and
  `last_run_id`: people, triage notes and runs were not shared. `evidence` stays; it is the
  finding. A `series` share lists the series' findings of every status; a `findings` share
  without a `status` stores `["open", "acked"]`, so that its meaning cannot move with a
  later default.
- **Chart and profile through a share.** The chart's `extent` is named only as far as the
  scope's window reaches; without `from`/`to` the chart shows that part (its latest week
  when it is large), the profile its trailing 28 days.
- **`resource_name` is null** for findings and overview shares.
- **More `detail` codes for 422**: `invalid_scope`, `invalid_expiry`, `invalid_password`,
  `invalid_label`, `invalid_resource`, `invalid_subject`, each with `errors`.
- **The longest expiry counts from the moment of the request**, also on `PATCH`: a link can
  be extended again and again, each time by an admin and in the audit log. `PATCH` on a
  share past its expiry is `409 ended` even before the job has run. A new grant ends an
  expired predecessor that the job has not ended yet, instead of `already_shared`.
- **Password attempts.** Every attempt is counted in `share.password` before the password
  is looked at, and the right one is taken back: attempts made at once cannot pass the
  limit together, and a right password costs nothing. Over the limit even the right
  password is a 429 until the minute is over; otherwise guessing could go on.
- **`TABAYYUN_SHARE_LINK_MAX_TTL` is at most 3650 days**; scope text has no control
  characters.
- **The link door resolves the share twice**: once in a short session, then the per-share
  limit and the password check (which take other connections and time) with no session
  open, then again in the session that reads. A password changed in between is a 401.
- **Without `TABAYYUN_SESSION_SECRET`** (dev mode) a link cannot be made (`409
  links_unavailable`) and the link door answers its 404; grants work.
- **The token in logs.** The token is part of the URL, so the access log of the api and
  the two log lines that name a path write `/api/share/[token]` instead. A proxy in front
  that keeps its own access log still records it; `deploy/README.md` says so.
- **The link door's headers** are set by path, so they are also on its 401, 404, 422 and
  429.
- **`share.viewed` has no actor**: `audit.record` takes `audit.Nobody` (org, address, user
  agent) beside an `Actor`. `share.created` names the subject flat (`subject_type`,
  `subject_id`, `subject_name`).
- **Not built:** deleting a workspace that still has findings or overview shares fails on
  the foreign key, as it does for suites and alert rules.

## Out of scope

- Share dialog, link viewer page, "Shared with me" page, inventory in admin: S12-2.
- `editor` grants and writing through a share; shares of datasets, suites, runs,
  comparisons and reports: with their pages (S13-2 for reports).
- Shares to people outside the org by account (they get a link), embeds with signed
  tokens, an org-wide switch for links: later, `04-authz-and-sharing.md`.
- Mail to the grantee: with S12-2.
