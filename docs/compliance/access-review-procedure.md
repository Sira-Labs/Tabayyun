# Access review procedure

> Part of the Tabayyun SOC 2 readiness pack (`docs/compliance/README.md`). A procedure for
> an operator of a Tabayyun installation, under `docs/compliance/access-control-policy.md`.
> It is not a SOC 2 report and not legal advice, and no examination of Tabayyun or of an
> installation has taken place.

## Operator fill-ins

| Field | Value |
|---|---|
| Reviewer (an org owner or admin) | `<<operator: name>>` |
| Second person who checks the reviewer's own access | `<<operator: name>>` |
| Cadence | `<<operator: quarterly; months>>` |
| Where the downloaded exports are kept | `<<operator: location with restricted access>>` |
| Source of truth for who works here and in which job | `<<operator: HR system, team list>>` |
| Deadline to fix what the review finds | `<<operator: e.g. five working days>>` |

## What the review answers

For every person, program and link with access to the organisation in Tabayyun: is it
still needed, and is the role still the least that does the job? And: was the answer
written down by a named person on a date?

## Before you start

- You need the org role owner or admin, and a passkey sign-in from the last 12 hours. An
  API token cannot do this (`api/src/tabayyun/routers/admin.py`).
- Have the current staff and contractor list ready.
- The export covers what Tabayyun knows. Collect the lists it cannot give you: who can
  sign in to the host, who has the database owner login, who administers the identity
  provider, who can read the secrets.

## Steps

1. **Download the export.** In the web app: **Admin** → Access review → **Download CSV**
   (`web/src/pages/admin/AccessReview.tsx`).
   By hand it is `GET /api/admin/access-review?format=csv` (the routes are described in
   `deploy/README.md`, "Audit log: retention and access reviews"). The page shows the export's
   SHA-256; it is also in the response header `X-Tabayyun-Content-SHA256`. The download is
   recorded as the audit event `access_review.exported` with that hash and the number of
   rows per section.

   The export is read in one database snapshot, so all sections show the same instant, and
   the same state always gives the same file and the same hash
   (`api/src/tabayyun/services/admin/access_review.py`,
   `api/tests/db/test_access_review.py`). It holds no token, key, password or hash. Cells
   that a spreadsheet would run as a formula are prefixed with an apostrophe.

2. **Store the file** where the table above says, unchanged. To show later that it is the
   file you reviewed, compare its hash with the audit event:

   ```bash
   sha256sum tabayyun-access-review-*.csv
   ```

3. **Go through each section.** The first column of the CSV names the section.

   | Section | One row is | Ask |
   |---|---|---|
   | `members` | A person in the org, with org role, joining date, last sign-in, identity issuers, disabled or not | Does this person still work with us? Is owner or admin still needed? Has someone not signed in for a long time? Is a disabled user still a member? |
   | `workspace_access` | One way a person holds a role in a workspace: `direct`, through a `team`, or through their `org_role` (owners and admins are admin everywhere) | Is the role the least that does the job? Does a person hold access in two ways where one was meant to end? |
   | `teams` | A member of a team (a team without members has one empty row) | Is the team's membership current? Is an empty team still needed? |
   | `service_accounts` | A program's account in one workspace with its role | Does the integration still exist? Who owns it? Does it need to write? |
   | `api_tokens` | A token of a service account: role, created, expires, last used, revoked or not | Is a token unused for long? Does an unrevoked token belong to an integration that ended? Is the expiry as short as it can be? |
   | `embed_keys` | A key that can sign embedded charts for a workspace | Is the embedding site still in use? |
   | `invitations` | An open invitation: email, roles, who invited, expiry | Is it expected? Is the address right? |
   | `shares` | A live share: what, to whom (a user, a team, or a link by its label), who made it, expiry | Is each link still needed? Does a link to outsiders have the shortest useful expiry? |

4. **Review the access Tabayyun cannot list** (host, database, identity provider,
   secrets) against your own lists, and note the result.

5. **Have the second person check your own rows.** A reviewer does not approve their own
   access.

6. **Fix what you found**, within the deadline above, in the web app's **Admin** area:
   remove members, change roles, remove people from teams, revoke tokens, disable service
   accounts, revoke shares and embed keys, revoke invitations. Each change is an audit
   event with your name. Disable leavers at the identity provider as well.

7. **Record the review.** Back on **Admin** → Access review, write a note and press
   **Record review**. The note says what was reviewed and what was changed, for example:
   "Q4 review against the staff list of 15 December. Removed two leavers, revoked the
   token of the retired export job, shortened one share link. Host and database access
   reviewed separately: no change." It can hold up to 2000 characters. The sign-off is the
   audit event `access_review.attested` with your name, the time, the note and the hash of
   the export you downloaded in step 1.

   The sign-off names the export from **before** your fixes: it says "this is the list I
   reviewed". The server accepts a sign-off only for an export of your org from the last
   30 days. If you want the record to show the state after the fixes too, download again
   and record a second sign-off ("state after remediation").

   By hand: `POST /api/admin/access-review/attestations` with `{"sha256": "…", "note": "…"}`.

8. **Check the record.** The sign-off appears under "Past sign-offs" on the same page
   (`GET /api/admin/access-review/attestations`, the last 50), and in **Admin** → Audit
   log under "Access reviews".

9. **Put the next review in the calendar.** Tabayyun does not remind you.

## What to show an auditor

| Question | Evidence |
|---|---|
| Was access reviewed each quarter? | The `access_review.attested` events: who, when, the note |
| What exactly was reviewed? | The stored CSV whose SHA-256 equals the `sha256` of the sign-off and of an `access_review.exported` event |
| Was the list complete and unaltered? | The export is generated by the server from the database in one snapshot; the hash ties the file to the server's record. The tests are `api/tests/db/test_access_review.py` |
| Were findings acted on? | The audit events between the export and the sign-off (`member.removed`, `api_token.revoked`, `share.revoked`, and so on), by the reviewer |
| Who can run a review? | Org owners and admins with a fresh passkey sign-in; `api/tests/db/test_admin_gate.py` |

Keep the audit log at least as long as the period an auditor looks at: with
`TABAYYUN_AUDIT_RETENTION_DAYS` set, the export and sign-off events are purged like any
other event when they are older than that (`docs/compliance/data-retention-and-disposal-policy.md`).

## Limits

- The export does not show host, database, identity-provider or secret access.
- It shows the state now, not the state on a past date; the audit log is the history.
- An org with one admin has nobody independent to check that admin's own access. Name a
  second person, even without a Tabayyun role, who reads the export.
- The sign-off records that a person said they reviewed. Whether they did it well is what
  your second person and your auditor judge.
- `last_sign_in_at` is the last sign-in the identity provider reported for any of the
  person's identities; a person who is signed in for weeks on one session does not appear
  as recent.
