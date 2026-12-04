# Spec 041 — Shares in the browser: dialog, link page, inventory

Sprint 12, story S12-2. Depends on:

- spec 040 and ADR-0020 (the shares API and its two doors; this spec is their web),
- spec 014 (admin area), specs 026, 029, 032 (series chart, findings, overview: what is shown),
- `docs/frontend/01-frontend-design.md` (Sharing UI), `02-security-baseline.md`.

Packages: `web/src/` (api client, router, layout, `shares.ts`, `pages/share/`,
`pages/admin/`, the series, findings and overview pages), `api/src/tabayyun/`
(`routers/shares.py`, `services/shares.py`: one route), `deploy/caddy/`, `docs/`.

## Goal

A workspace admin shares what is on screen from where it is: a "Share" button on a series,
on the findings list and on the overview opens a dialog with two tabs, People (a user or a
team of the org) and Link. The dialog says exactly what the share will show before it is
made, and shows a new link once, with a button that copies it. Whoever opens the link sees
a page without navigation, a banner that says what is shared, by which workspace and until
when, and nothing else of the product. A signed-in grantee finds their grants under "Shared
with me" and reads them through the same page inside the shell. Admin has a list of the
workspace's shares with revoke, and the switch that turns links off for a workspace.

## User story

As a plant operator (persona 3) I open the vibration series of a pump, press "Share", choose
"Link", "the last 30 days", "expires in 7 days", and paste the link into my mail to the
contractor. They open it on a phone, without an account, and see the chart and the findings
of those 30 days under a line that says what they are looking at.

## Interface

### API: one new route

`GET /api/shares/subjects?q=` (workspace admin, limit `share.write`): who a grant can go
to. `200` with `{"users": [{"id", "name", "email"}], "teams": [{"id", "name"}]}`: active
members of the org (not disabled, not the bootstrap user) and teams of the org whose name
or email contains `q` (case-insensitive; trimmed; at most 100 characters, `422` beyond),
at most 20 of each, by name. Without `q`, the first 20 of each. It needs no passkey, as the
other share routes need none.

### Web: the client

- `api.ts`: `apiGet` and `apiSend` take an optional `{ headers, anonymous }`. An anonymous
  request sends no workspace header and a `401` does not go to the login page.
- `shares.ts`: types of spec 040; `sharesApi` (list, create, revoke, subjects);
  `doorOf(base, password?)` with `summary`, `series`, `chart`, `profile`, `findings`,
  `overview` for `/api/share/{token}` (anonymous, password header percent-encoded) and
  `/api/shared/{id}`; `scopeText(resourceType, scope, window)`: the sentence that says
  what a share shows; expiry choices; `shareErrorText(code)`.

### Web: the dialog

"Share" (admins of the workspace only; nobody else sees the button) on:

| Page | Resource | Scope taken from the page |
|---|---|---|
| `/series/$seriesId` | `series`, this series | the layer on screen; the window: "what is on screen" (the chart's window), "the last N days" (1–3650, default 30) or "everything" |
| `/findings` | `findings` | `status`, `severity`, `check_id` of the list's filter; the window: "the last N days" (default 30) or "everything" |
| `/` (overview) | `overview` | `days`, `asset`, `source` of the page |

The dialog (`role="dialog"`, the existing focus trap) has the heading "Share {what}", the
sentence of what will be shown, two tabs (`role="tablist"`, arrow keys) and, below them,
the live shares of this resource with their state and "Revoke".

- **People:** a search box over `GET /api/shares/subjects`, results as two groups (People,
  Teams); one is picked. "Can view" (no role choice). Expiry: "No expiry" (default), 7, 30,
  90 days, or a date and time. An optional note (label). "Share with {name}".
- **Link:** expiry 1, 7, 30 (default), 90 days or a date and time; an optional password
  (8 to 200 characters) with show/hide; an optional note. "Create link". After creation the
  tab shows the full URL (`{origin}/share/{token}`) in a read-only field with "Copy", the
  line "This link is shown only now.", and "Create another".
- On the findings page, filters the share cannot carry (dimension, assignee, feedback,
  search text, an open group) are named under the sentence: "Not part of the share: …".

### Web: reading a share

- `/share/$token`: outside the signed-in layout; no session is asked for and no
  navigation is shown. Brand, then the banner: what is shared (`scopeText`), "from
  workspace {name}", "read-only", "expires {date}". Below it, by resource type:
  - series: name, unit, scores; the chart (zoom and pan inside the window; the page's own
    range bar limited to the window); the profile; the findings as a list (severity, check,
    window, summary, status), 50 at a time with "Show more";
  - findings: the same list, with the series' name;
  - overview: tiles, worst series, findings per day, sources; nothing in them is a link.
  A link with a password shows a form instead (password, "Open"); the password is kept in
  memory only and sent with each request. Every refusal of the link is one page: "This
  link does not work. It may have expired or been revoked." `429` says when to try again.
- `/shared`: "Shared with me": the caller's grants (what, workspace, via which team,
  expiry), each a link to `/shared/$shareId`; an empty state. A nav link "Shared with me".
- `/shared/$shareId`: the same reader inside the shell, through the grant door.
- Both `/shared` routes render for a member without any workspace role.

### Web: admin

- A tab "Shares" in `/admin` (workspace admins and org admins), for the current workspace:
  filter Active / Ended / All; a table (card list below 640 px) with what, to whom (name,
  or "Link" with "password" when it has one), scope sentence, expires, views and last view
  (links), created by, state; "Revoke" on live ones, after a confirmation; "Show more"
  (pages of 50).
- Workspace card, edit form: a checkbox "Allow links without login" (`public_links`).
  Switched off, the Link tab says that links are switched off for this workspace.

### Edge

`deploy/caddy/Caddyfile`: responses for `/share/*` carry `Referrer-Policy: no-referrer`,
`X-Robots-Tag: noindex` and `Cache-Control: no-store`, so that the token is not sent as a
referrer by the page's own requests, not indexed and not kept by a cache.

## Behaviour

1. The dialog reads nothing until it is opened. Opening it reads the live shares of the
   resource; typing in People searches after 250 ms of quiet, from the first character.
2. The sentence under the heading is computed from the scope that will be sent; the same
   function writes the banner of the reader and the inventory's column, from the stored
   scope. Times are the reader's local time with the zone named.
3. Creating: `409 already_shared` says "{name} already has this"; `links_disabled` and
   `links_unavailable` say that links are not available in this workspace;
   `invalid_expiry`, `invalid_password`, `invalid_scope` show the server's message at
   their field; `unknown_subject` asks to pick again. The list of live shares refreshes.
4. The token of a new link exists in the tab's state only: closing the dialog, creating
   another or leaving the page drops it. "Copy" uses the clipboard API and announces
   "Copied" (`aria-live`); where the clipboard is refused, the field is selected and the
   line says "Press Ctrl+C to copy".
5. Revoking asks first ("Revoke the link …?" / "Stop sharing with {name}?"), then the row
   leaves the live list.
6. The link page makes one `GET {door}` when it opens (that is the counted view), then
   the routes of its resource type. A `401 password_required` shows the password form; a
   `password_wrong` says "That is not the password." and keeps the form; neither goes to
   the login page. The page sets its title to "Shared: {what}" and never shows the token.
7. The reader's chart asks only for windows inside the scope's window; "Back" and the
   presets stay inside it. Without a window in the scope the series' whole extent is free.
8. The reader shows no assignee, no triage controls, no links into the workspace and no
   download.
9. `/shared/$shareId` of a share that is not the caller's, ended or a link's id shows the
   same refusal page inside the shell.
10. The Shares tab needs no passkey; it is listed for workspace admins. An org admin sees
    it for the workspace picked in the header.

## Acceptance criteria

- [x] `GET /api/shares/subjects` answers admins with matching active users and teams of the
      org only; editors and other orgs get nothing.
- [x] An admin creates a link from the series page with the window on screen; the dialog's
      sentence, the reader's banner and the inventory's column say the same scope.
- [x] The new link's URL is shown once and can be copied; it is not in the inventory.
- [x] `/share/$token` renders without a session and without navigation: series (chart,
      profile, findings), findings and overview shares.
- [x] A password link asks for its password, reports a wrong one and a rate limit, and
      never redirects to the login page.
- [x] A dead link shows the one refusal page.
- [x] People: search, pick a user or a team, share, see `already_shared`; the grantee sees
      it under "Shared with me" and reads it, also without a workspace role.
- [x] Findings share: carried filters are sent, the others are named as not part of it.
- [x] Admin → Shares lists, filters, pages and revokes; the workspace switch turns links
      off and the dialog says so.
- [x] Editors and viewers see no "Share" button and no Shares tab.
- [x] `/share/*` is served with `no-referrer`, `noindex` and `no-store` at the edge.
- [x] Keyboard only: open the dialog, change tab, create, copy, close; focus returns to
      "Share".
- [x] Seen in Chromium against a local api, light and dark, desktop and 390 px;
      screenshots in `docs/assets/screenshots/` and in the PR.

## Test cases

API (`api/tests/db/test_shares.py`): `subjects_search_users_and_teams`,
`subjects_roles_and_other_org`; `test_rls.py` route list; `test_edge_headers.py` for
`/share/*`.

Web (Vitest): `shares.model.test.ts` (scope sentences for every scope form, expiry
choices, error texts, findings filter mapping); `share.dialog.test.tsx` (series: window
choices and the request body; link created, shown once, copy and its fallback; people:
search, pick, share, `already_shared`; links disabled; revoke; keyboard and focus;
non-admins see no button); `share.dialog.findings.test.tsx`, `share.dialog.overview.
test.tsx`; `share.link.test.tsx` (no session calls, no navigation, banner, three resource
types, password form, wrong password, 429, dead link, no workspace header, no redirect);
`shared.withme.test.tsx` (list, empty, reader through the grant door, member without a
workspace); `admin.shares.test.tsx` (list, filter, more, revoke, tab visibility, the
workspace switch); `api.test.ts` (anonymous requests).

## Implementation notes

- **Links switched off** are reported when a creation is refused (`409 links_disabled`),
  not when the dialog opens: only the passkey-gated admin API tells whether a workspace
  allows links. The workspace card says "links without login are off".
- **The Shares tab and the passkey.** The tab itself calls only `/api/shares`, which asks
  for no passkey; but the admin page asks for one before it shows any tab, and that is
  left as it is. Behaviour 10 holds for the API, not yet for the page.
- **The banner of a relative window** adds the span it resolves to now ("… of the last 30
  days (now A to B)"); dialog and inventory show the rule only.
- **A findings share always sends its `status`** (`["open","acked"]` for the default list,
  `"all"` for all), so the sentence is computed from what is sent.
- **The dialog lists the first 50 live shares** of the resource and points to Admin →
  Shares beyond that; for findings and the overview these are all of the workspace's
  shares of that type.
- **`ApiError.retryAfter`** carries the `Retry-After` of a 429; the body has no seconds.
- **The dialog's focus trap** counts real tab stops only (not hidden elements, not the
  unchecked radios of a group); the share dialog needs it, the inbox's dialog is unchanged.
- **`public_links` is sent** with a workspace's save only when the checkbox was moved.
- **The reader** shows 50 findings at a time for series shares too; a finding of a series
  share zooms the chart inside the window. A failure that is not a refusal (5xx, network)
  says "Could not open this" with "Try again"; the dead-link page is for refusals.
- **The 401 handler ignores `/share/…`** besides the anonymous requests, so a token can
  never travel to the login page as `next`.
- **The edge** sets `Referrer-Policy` in two blocks whose matchers exclude each other
  (`/share/*` and the rest), so no directive order decides. The web image validates the
  Caddyfile when it is built. Not seen through a running Caddy before the merge; checked
  on staging after it.
- **Screenshots** are in `docs/assets/screenshots/` (`share-*.png`, `admin-shares-*.png`).
  The link in the dialog's screenshot is of a local database that no longer exists. The
  grantee's "Shared with me" and reader were not seen in a browser: in dev sign-in mode
  everybody is one user. Vitest covers them.

## Out of scope

- Changing a share after it was made (label, expiry, password): the API has it; the
  inventory gets it with S13.
- Mail to a grantee; shares of comparisons, runs and reports: S13-2.
- An Embed tab, an org-wide switch for links: later, `04-authz-and-sharing.md`.
- A bottom navigation bar on phones: S12-6.
