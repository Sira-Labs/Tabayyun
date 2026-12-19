# Spec 058 — DST interval count and the monthly estimated share

Sprint 14, story S14-3. Depends on spec 005 (sampling regularity, check 5), spec 042 (metering
groups and the metering checks, ADR-0021) and spec 036 (reads of a layer). Packages:
`core/tabayyun-core` (`checks/sampling_regularity.rs`, `registry.rs`), `api/`
(`services/estimated_share.py`, `routers/groups.py`, tests), `docs/`, `TASKS.md`.

## Goal

The day-count rule that check 5 has always described is built: a regular-interval series is
judged on its expected number of samples per **local** day in a timezone. On a clock change a
quarter-hourly meter has 92 intervals on the spring-forward day and 100 on the fall-back day;
those days pass, a day with any other count is a finding. And a metering group (one meter)
reports per calendar month of the workspace's timezone how many of its interval series' samples
are estimated, so the share a metering standard puts a limit on can be read from the API.

## User story

As a metering analyst (persona in `01-product-vision.md`) I run check 5 with my zone,
`Europe/Berlin`. The 23-hour and 25-hour days of the clock changes raise no finding, a normal
day that lost an interval does, and a spring-forward day that was padded to 96 does too. For a
meter I read the monthly estimated share of its interval series (`GET …/estimated-share`) to
show how much of a month was estimated, UBP §1.5.1's limit being 10 % per month.

## Interface

### Check 5 — `tby.sampling_regularity` gains part (c)

| Param | Default | Meaning |
|---|---|---|
| `timezone` | `"UTC"` | IANA zone name of the meter's local days (e.g. `Europe/Berlin`) |

The existing parameters (`jitter_tol`, `min_regularity`, `segment_ns`, `change_tol`,
`severity`) are unchanged. An unknown zone name is `InvalidParams` when the check is built
(`Registry::build`), like the other energy checks' out-of-range values.

The catalogue's rule (c): for a regular-interval series the expected samples per local day are
the local day's length divided by the expected interval — 92/96/100 quarter-hours, 46/48/50
half-hours — and a day whose count differs is a finding.

1. The rule runs when the frame's expected interval (metadata, else the snapped modal step, as
   in the rest of the check) is at most a day and divides 86 400 s evenly; otherwise it is
   silent (no day of such a series has a fixed count).
2. Local days are days of `timezone`. A local day starts at the first instant whose local date
   is that date, so a zone whose midnight is skipped (Africa/Cairo, 24 April 2026) or repeated
   still has one start and one end, and a clock-change day is 23 h or 25 h long.
3. A day is judged when every one of its expected grid positions (`day_start + k × interval`,
   `k = 0 … expected − 1`) lies inside the evaluation window. The first and last day of a frame
   that the window only partly covers are therefore not judged; a frame of whole days is judged
   from its first to its last day. A local day that holds no sample at all is the completeness
   check's finding and is not judged here.
4. Observed is the number of samples of the frame that belong to the day's grid: a sample is
   assigned to the grid position nearest to it, so the samples counted are those in
   `[day_start − interval/2, day_end − interval/2)` — all samples, whatever their quality. A
   sample with sub-interval jitter around midnight therefore stays in its own day instead of
   turning a complete day into 1441 / 1439 (a missing sample is the completeness check's
   finding as well).
5. Observed ≠ expected gives one finding over the day window: dimension integrity, the check's
   severity, `score_impact` = the window's overlap fraction. Summary names the local date,
   observed, expected and the zone. Evidence: `day` (day start, ns UTC), `local_date`
   (`YYYY-MM-DD`), `observed`, `expected`, `timezone`, `day_seconds`, `interval_ns`. One metric
   per judged day: `day_intervals` at the day start.
6. With the default `UTC` the rule judges UTC days (86 400 / interval expected), as the
   catalogue's rule says for a zone-less run.

### API — `GET /api/series-groups/{group_id}/estimated-share`

Query parameters:

| Param | Default | Meaning |
|---|---|---|
| `year` | the current year of the workspace's zone | calendar year, 1971–2199 |
| `layer` | `raw` | `raw`, `corrected@latest` or `corrected@v{n}` |

A meter is a `metering` series group (ADR-0021); its `interval` member is the series reported.

Response (200):

```json
{
  "group_id": "…", "group_name": "Meter 1",
  "series_id": "…", "external_id": "M1",
  "year": 2026, "timezone": "Europe/Berlin",
  "layer": "raw", "layer_version": null,
  "months": [
    {"month": "2026-01", "intervals": 2976, "estimated": 14, "share": 0.004704}
  ]
}
```

Behaviour:

1. Months are calendar months of the workspace's `timezone` (`workspaces.timezone`); a local
   month runs from the first instant of its first local date to that of the next month's, with
   the same skipped/repeated-midnight handling as the check.
2. `intervals` is the number of samples of the requested layer whose timestamp lies in the
   month; `estimated` those of quality `estimated` (cache code 3); `share` is
   `estimated / intervals`. Only months with at least one interval are listed, in ascending
   order.
3. The rows come through the same layer read as the other window endpoints: `raw` reads the
   raw layer; `corrected@latest` and `corrected@v{n}` lay the approved corrections up to that
   version over it (spec 035). `layer` and `layer_version` name what was read.
4. Errors: 404 unknown group; 422 `field: kind` when the group is not `metering`; 422 for an
   invalid layer, an unknown version (`unknown_layer_version`), a year outside 1971–2199 or a
   year that would read more rows than `chart_max_rows` (`window_too_large`); 503
   `cache_unavailable`. A series with no rows in the year answers `months: []`. The group is
   looked up before `year` is defaulted, so another tenant's group id is a 404 without a query.
5. Only the interval member is reported; the register and reactive members of the group are
   not part of the share. The endpoint needs a read scope (`viewer` or above).

## Acceptance criteria

- [x] `Europe/Berlin`, quarter-hours: the spring-forward day 2026-03-29 (92 samples) and the
      fall-back day 2026-10-25 (100 samples) give no finding from check 5; a normal day with 95
      intervals does; a spring-forward day padded to 96 does (expected 92).
- [x] `UTC` (the default): a UTC day with 92 samples is a finding with expected 96.
- [x] A partial first or last day of a frame is not judged; a frame of whole days is.
- [x] An unknown `timezone` is refused when the check is built and by the API's suite
      validation.
- [x] `GET …/estimated-share?year=2026` returns `intervals`, `estimated` and `share` per local
      month of the workspace; samples at 22:00Z on 31 March are in April for a `Europe/Berlin`
      workspace and in March for `UTC`; `layer=corrected@latest` reads the corrected layer;
      a non-metering group is 422, an unknown group 404, a bad layer 422.
- [x] Catalogue entry 5, `TASKS.md` and `CHANGELOG.md` are updated; the catalogue's check count
      does not change (no new check id).

## Test cases

Core (`checks::sampling_regularity::tests`): `dst_spring_forward_day_passes`,
`dst_fall_back_day_passes`, `normal_day_missing_an_interval_is_flagged`,
`spring_forward_day_padded_to_96_is_flagged`, `utc_day_with_92_samples_is_flagged`,
`partial_edge_days_are_not_judged`, `jittered_complete_days_pass` (midnight samples 2 s early,
within `jitter_tol`, still count in their own day), `non_dividing_interval_judges_no_day`;
registry (`registry::tests`): `unknown_timezone_is_invalid`.

API unit (`api/tests/test_estimated_share.py`): `month_bounds_follow_dst` (Berlin, 23 h and
25 h days' months), `month_bounds_of_a_zone_whose_midnight_is_skipped` (Africa/Cairo),
`year_window_spans_the_local_new_year`, `monthly_counts_count_estimated_samples`.

API DB (`api/tests/db/test_estimated_share.py`):
`test_estimated_share_months_follow_the_workspace_timezone` (a Europe/Berlin workspace and a
UTC one on the same uploads), `test_estimated_share_reads_the_corrected_layer` (a metering
group of the corrections lab's series; `impute.linear` fills three estimated hours),
`test_estimated_share_refusals` (kind, group, layer, version, year). `api/tests/db/test_rls.py`
gains the route in `ROUTES` for the cross-tenant and coverage tests.

## Implementation edits

- **Days without a sample are not judged**: a local day the frame holds nothing for is the
  completeness check's finding; the day rule visits the local dates of the samples.
- **A day's bounds come from the tz database, not from local midnight arithmetic**: the start
  is the first instant whose local date is the day (binary search over UTC seconds ±18 h),
  which is the same answer where midnight is skipped or repeated. The API's month bounds use
  the same rule in Python's `zoneinfo`.
- **The check validates its parameters when it is built** (the tolerances, the segment length
  and the zone) as the energy checks do, so a bad suite is refused at `Registry::build`.
- **`chrono-tz` is now a direct dependency of `tabayyun-core`**; it was already in
  `Cargo.lock` through arrow-array 59 and covered by the existing advisory ignore in
  `deny.toml`, so no crate enters the tree (the lock only gains two edges).
- **Day length outside 22–26 h is ignored**: bounds from timestamps near `i64::MIN`/`MAX`
  saturate and must not look like a day.
- **The size guard of the share route reads the raw extent**: the corrected layer is composed
  from raw rows and overlays (spec 035), so the raw coverage is the right estimate.
- **`year` is optional**: without it the current year of the workspace's zone is reported; the
  group is looked up first, so another tenant's id is a 404 without any query parameters.

## Out of scope

- No web page: the endpoint is API only (a meter page or the report can show it later; a
  follow-up is noted in `TASKS.md`).
- No per-register or reactive share, and no breakdown by substitution code (the codes live on
  corrections, spec 057); the share counts the corrected layer's `estimated` samples.
- The check takes its zone as a parameter; defaulting it from `workspaces.timezone` when a
  suite is created is a follow-up (a suite is a portable dataset object and may be moved by
  YAML, so its zone stays a value it stores).
- Local months for the report and overview pages; they stay UTC days (specs 032, 048).
