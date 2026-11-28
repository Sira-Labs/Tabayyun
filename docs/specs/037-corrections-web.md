# Spec 037 — Corrections in the browser: select, preview, propose, approve

Sprint 11, story S11-4. Depends on:
- spec 035 (corrections API), spec 036 (`layer=` on chart and profile, `corrected_score`);
- spec 025 (the series page and its chart), spec 029 (findings on the series page);
- spec 007 (workspace roles in the web).

Packages: `api/src/tabayyun/` (one route: the preview), `web/src/` (the series page), `docs/`.

## Goal

On a series' page an editor marks a window on the chart, chooses a repair, sees what it
would do (the curve before and after, and the counts) and proposes it with a reason. The
series' corrections are listed with their state; an editor approves or rejects a computed
one. Everybody can switch the chart to the corrected layer and sees the series' score pair,
"61.0 → 94.0 corrected". The whole flow works from the browser, with the keyboard too.

## User story

As a metering analyst, I open the finding "gap of 3 h" on feeder F-12, press "Correct this
window", choose linear interpolation, see twelve samples appear on the dashed line where
the gap was and "12 added, 0 left", write "modem down, see ticket 4711" and propose it. My
colleague opens the series, looks at the same preview, and approves; the score next to the
name now reads "61.0 → 94.0 corrected".

## Interface

### API: preview

`POST /api/series/{series_id}/corrections/preview` (editor), body as for proposing without
`reason` and `finding_id`, plus `width` (pixels, 100 to 4000, default 800):

```json
{"method": "impute.linear", "params": {}, "from": "<ns>", "to": "<ns>", "width": 800}
```

→ 200

```json
{
  "window": {"from": "…", "to": "…"},
  "shown": {"from": "…", "to": "…"},
  "base_version": 2,
  "stats": {"rows": 96, "changed": 0, "added": 12, "removed": 0, "unrepaired": 0},
  "ranges": [{"from": "…", "to": "…", "changed": 0, "added": 12, "removed": 0}],
  "before": {"ts": ["…"], "values": [1.0], "n_raw": 84},
  "after": {"ts": ["…"], "values": [1.0], "n_raw": 96}
}
```

- Nothing is stored and nothing is written to the cache. The operation runs on the series'
  corrected layer at its highest approved version, exactly as `apply_repair` would.
- `shown` is the window widened by a quarter of its length on each side (inside what was
  read); `before` and `after` are that range of the base and of the result, downsampled to
  `width` like the chart's points (M4), gaps as nulls.
- Validation and errors as for proposing (422 with the core's message); more rows than
  `TABAYYUN_CORRECTION_MAX_ROWS` is 422 `window_too_large`; a cache error is 503; viewers
  403; other workspaces 404.

### Web: the series page `/series/$seriesId`

URL keys added: `layer` (`raw`, omitted, or `corrected@latest`).

- **Header.** The score reads "61.0" as today; with a `corrected_score` it reads
  "61.0 → 94.0 corrected", with the title "Raw and corrected layer scored with the same
  checks, version 3".
- **Layer switch.** Shown when the series has a `corrected_score` or an approved
  correction: two buttons "Raw" and "Corrected" (`aria-pressed`), which set `layer`. The
  chart and the profile panel read that layer; the legend says which one is shown.
- **Correct a window** (editors; the section "Corrections" under the chart):
  - "Select on chart" (a pressed button while on): a drag on the chart then marks the
    window instead of zooming, and the marked window is drawn as a band. "From" and "To"
    fields (datetime-local, as in the range bar) hold the same window and can be typed.
    "Use the visible window" takes the chart's range. On a selected finding, "Correct this
    window" fills the window with the finding's and remembers the finding.
  - "Repair" select with the seven operations in plain words (below) and the fields of the
    chosen one; "Reason" (required, up to 2000 characters).
  - "Preview" asks the API and shows: the sentence of counts ("12 samples added, 0 changed,
    0 removed; 0 could not be estimated"), a chart of the shown range with the curve
    before (grey) and after (blue), the window as a band, and "View as table" with the
    ranges. A change of the window, the repair or its fields clears the preview.
  - "Propose" sends the correction; it is enabled once the form is valid (a preview is not
    required). 422 details are shown at their fields, as in the alert form.
- **Corrections list** (everybody): newest first: version, state (badge), repair in words,
  window, who proposed it and when, the counts once computed, the error when failed. A
  proposed one is polled every two seconds until it is computed or failed. Opening one
  shows reason, ranges, the decision (who, when, note) and its preview (asked again for its
  repair and window while it is not decided).
  - Editors get "Approve" and "Reject" (with an optional note) on a computed one, and
    "Reject" on a proposed one. 409 `stale` reads "Another correction of this window was
    approved since this one was computed. Propose it again." with "Propose again", which
    fills the form from it. After an approval the series, its scores and the chart are
    read again.
- **Operations in words:** Mask (mark as bad) · Clamp to limits (min, max) · Remove
  duplicate timestamps (keep first/last/mean) · Fill gaps on a straight line (largest gap,
  a duration) · Fill gaps like the same time on other days (days, same weekday) · Resample
  to a grid (a duration) · Scale and shift (scale, offset). Durations are typed as `15m`,
  `1h`, `1d`.

## Behaviour

1. **Viewers** see the layer switch, the score pair and the list, and no form or decision
   buttons.
2. **Select mode** only changes what a drag does; keys and double-click on the chart keep
   their meaning, and leaving the mode restores drag-to-zoom. The window can always be set
   without the pointer.
3. **Approval policy.** An editor of the workspace approves, also their own proposal; this
   is the workspace policy until RepairFlows bring a setting (R2). The page says who
   proposed and who decided.
4. **States** of every request are shown: loading, the API's error text, an empty list
   ("No corrections yet").
5. **Layer.** `layer=corrected@latest` is kept in the URL across zoom and pan; the chart's
   ETag-based caching is the API's.
6. **The preview stores nothing**, also when it fails.

## Acceptance criteria

- [ ] The preview route returns counts, ranges and both curves, stores nothing, and refuses
      as above.
- [ ] An editor marks a window by drag, by typing or from a finding, previews and proposes;
      the list shows the correction and follows it to `computed`.
- [ ] Approve, reject, the `stale` message with "Propose again", and the refresh of score
      and chart after an approval.
- [ ] The layer switch reads the corrected layer in chart and profile and is kept in the URL.
- [ ] The score pair is shown when the series has a corrected score.
- [ ] A viewer sees the list and the switch and no form or buttons.
- [ ] The flow is seen in Chromium against a local api, light and dark and at phone width.

## Test cases

- **API, database** (`api/tests/db/test_corrections_preview.py`): `preview_counts_and_curves`,
  `preview_stores_nothing`, `preview_builds_on_approved`, `preview_validation`,
  `preview_too_large`, `preview_roles_and_tenancy`.
- **Web** (Vitest): `corrections.model` (operations, their fields and validation, durations,
  the sentence of counts), `seriesChart` (`layer` in the URL helpers),
  `series.corrections` (select by drag in select mode, typed window, from a finding,
  preview, propose with 422, list and polling, approve, reject, stale and "Propose again",
  viewer), `series.layer` (switch, chart and profile requests carry the layer, score pair).

## Implementation notes

(filled in when done)

## Out of scope

- A workspace setting for the approval policy, dual approval and auto-approval: R2.
- Corrections across several series at once, and a page listing all corrections of the
  workspace: after R1.
- Publishing a corrected series: S11-5. Corrected layer on the compare page's controls
  (the API takes it; the page keeps raw): with S11-5.
