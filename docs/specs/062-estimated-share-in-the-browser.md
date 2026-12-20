# Spec 062 — The monthly estimated share in the browser

Sprint 14, follow-up of story S14-3 (spec 058). Packages: `web/`
(`estimatedShare.ts`, `pages/series/EstimatedSharePanel.tsx`, `pages/SeriesDetail.tsx`,
`__tests__/`), `docs/`, `TASKS.md`, `CHANGELOG.md`.

## Goal

On the page of a meter's interval series, a panel shows the monthly estimated share the API
already answers (`GET /api/series-groups/{id}/estimated-share`, spec 058): per local month of
the workspace's timezone the intervals, how many of them are `estimated`, and their share.
Until now the route had no page; an analyst had to call it by hand. The panel appears only
where the number has a meaning: when the series is the `interval` member of a `metering`
series group.

## Interface

No API change. The web reads two existing routes:

- `GET /api/series-groups?series_id={seriesId}` (spec 008): the groups the series belongs
  to, to find the one `metering` group whose `interval` member is this series.
- `GET /api/series-groups/{groupId}/estimated-share` (spec 058) with `year` (omitted on the
  first request: the API answers for the current year of the workspace's timezone) and
  `layer=corrected@latest` when the page shows the corrected layer (no `layer` for raw).

New UI: a section "Estimated share" in the side column of `/series/$seriesId`, after the
Baseline panel, and only for a series that is the `interval` member of a `metering` group.
It shows:

- the group's name, the year of the answer and the timezone its months are counted in;
- the layer: "Raw layer", or "Corrected layer, version N" / "Corrected layer: no correction is
  approved yet, so this is the raw data" when `layer_version` is null;
- a year control: "Previous year" and "Next year" buttons around the year shown;
- one line per month the API returns: the month (`YYYY-MM`), its share as a percentage, and
  "N of M intervals estimated".

A series that is not such a member renders nothing: no heading and no share request.

## Behaviour

1. On the series page the panel asks for the series' groups — every page of them (the
   metering group may be older than the API's first 100). A failed read shows nothing (the
   panel is an aside to the page, like the threshold suggestions); no share is requested.
2. When the series is the `interval` member of a `metering` group, the share is requested
   without `year` for the raw layer, or with `layer=corrected@latest` when the URL shows the
   corrected layer. The year the answer names is the year shown; the first request does not
   guess it in the browser.
3. "Previous year" / "Next year" request the year shown − 1 / + 1 and the answer's `year` is
   shown, never the click's value.
4. A share is a fraction: shown as a percentage with one decimal below and above 10 % ("0 %",
   "<0.1 %" for a positive share under 0.1 %, "0.4 %", "12.3 %", "100 %"); numbers are grouped.
5. Months the API does not return (no rows) have no line. When the answer has no months at
   all, the panel says "No data of this series in {year}."
6. While the first answer loads the panel says "Loading…"; a failed share request shows
   "Could not load the estimated share: …" (the API's message) and no list. A refusal by a
   year out of range (`window_too_large`) is that error line too; the year stays what it was,
   with its buttons: the last answer that arrived stays on screen while the next year loads
   or fails, the same click again retries the refused year, and the control stops at 1971
   and 2199, the years the API answers for. Approving or rejecting a correction reloads the
   share.
7. Opening another series starts on the current year again (the panel is keyed by the series
   id).
8. A metering group whose `interval` member is another series does not show the panel on this
   series; the share of the group is shown on the interval series' own page.

## Acceptance criteria

- [x] A series that is the `interval` member of a `metering` group shows the heading
      "Estimated share", the group's name, timezone, year and the month lines with their
      shares; the first share request carries neither `year` nor `layer`.
- [x] A series with only a non-metering group, or with a metering group whose `interval`
      member is another series, shows no panel and makes no share request.
- [x] With `?layer=corrected@latest` the share request carries `layer=corrected@latest`; on
      the raw layer it carries no `layer`; the caption names the layer and its version.
- [x] "Previous year" and "Next year" request `year=` the shown year ∓ 1 and show the year
      of the answer even when it differs from the request.
- [x] An answer without months shows "No data of this series in {year}."
- [x] A failed share request shows the error line and no list; a failed groups read shows
      nothing.
- [x] `shareText` gives "0 %", "<0.1 %", "0.4 %", "12.3 %" and "100 %".
- [x] The series page tests that stub the API answer the groups request with an empty list.
- [x] `TASKS.md` and `CHANGELOG.md` are updated.

## Test cases

`web/src/__tests__/series.estimatedShare.test.tsx` (vitest, the app rendered at
`/series/$id` with `stubFetch`): the panel on a metering group's interval series with the
month lines and the request shapes; no panel for a non-metering group and for the register
member of a metering group; the corrected layer; the year buttons; no months; a failed share
request; a failed year click that keeps the year and its buttons and retries it (spec 062,
behaviour 6); the year control stopping at 2199; the groups read over two pages; a failed
groups request. `estimatedShare` unit tests: `shareText` and
`meteringGroupOf`. The existing series page tests (`SeriesDetail.test.tsx`,
`series.corrections.test.tsx`, `series.suggestions.test.tsx`, `compare.page.test.tsx`,
`admin.shares.test.tsx`) answer the new groups request with an empty list and run unchanged.

## Out of scope

- A page listing the metering groups and choosing a year without a series page (a group
  page, like the compare view's, would need its own design).
- A guideline marker (UBP p.105, at most 10 % of a month estimated) or any threshold colour:
  the panel shows the number the API returns; a check that judges it is the "published VEE
  rules no check can express yet" follow-up in `TASKS.md`.
- A breakdown by substitution code (spec 058, out of scope then) and the register or reactive
  members of the group.
- CSV export of the table; share links to the panel; any API change.
