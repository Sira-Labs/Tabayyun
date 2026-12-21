# Spec 066 — Physics-aware imputation: `impute.clear_sky` and `impute.power_curve`

Sprint 15, story S15-3. Depends on: spec 034 (the repair module), spec 057 (`step`, the
usable samples an imputer is given, `impute.precedence`), spec 061 (the reference lookup of
`repair/reference.rs`), spec 043 (the solar position and the Haurwitz clear-sky model in
`solar.rs`, the site's location in the metadata), spec 044 (the `turbine` group: a power
series and the wind speed at it), spec 035 (the corrections API). Packages:
`core/tabayyun-core` (module `repair`), `core/tabayyun-py`, `api/`, `web/`, `docs/`.

## Goal

Two imputing operations that know what the series measures. `impute.clear_sky` fills a gap
in a PV plant's power (or in an irradiance series) with the clear-sky curve of the site,
scaled by what the plant gave at the same solar time on the neighbouring days and by what it
gave on the rest of the same day. `impute.power_curve` fills a gap in a turbine's power from
the wind speed at it, through the turbine's own power curve. Both mark what they fill as
estimated, return lineage, and can be proposed, previewed and applied as corrections.

## User story

As an asset analyst, I fill three missing hours in a plant's production on a cloudy day and
the estimate follows the sun at that day's level, and I fill a turbine's missing day from
its anemometer instead of from the days around it, which had other wind.

## Interface

Two more variants of `tabayyun_core::repair::Op`; in JSON:

```json
{"method": "impute.clear_sky", "days": 4}
{"method": "impute.power_curve", "bin_width": 0.5, "min_bin": 5}
```

| Parameter | Operation | Default | Meaning |
|---|---|---|---|
| `days` | clear_sky | 4 | Reference days before and after, 1 to 60. |
| `bin_width` | power_curve | 0.5 | Width of a wind-speed bin in m/s, above 0. |
| `min_bin` | power_curve | 5 | Pairs of power and wind speed a bin needs to have a centre, at least 1. |

An operation may need more than the series itself:

```rust
pub struct Context<'a> { pub wind_speed: Option<&'a SeriesFrame> }   // Default: nothing
pub fn repair_with(raw: &SeriesFrame, window: Window, op: &Op, context: &Context) -> Result<Repaired>;
pub fn repair(raw, window, op) -> Result<Repaired>;                  // repair_with, empty context
```

`METHODS` has fourteen names, the two new ones after `impute.kalman`. Both are imputing
operations and valid steps of `impute.precedence`.

Python binding: `repair(...)` takes an optional `wind_speed` table (columns as the data's)
with `wind_speed_meta_json`; `validate_repair` accepts both methods.

API: `POST /api/series/{id}/corrections/preview` and `POST /api/series/{id}/corrections` take
both methods. `impute.power_curve` takes no series id in its parameters: the wind speed is
the `wind_speed` member of the `turbine` group in which the series is the `power` member.
The web's correction form offers both.

## Behaviour

Both need the series' sampling interval. "Usable", "hole" and "missing timestamp" are spec
034's; only the usable samples handed to the step are built on (spec 057).

**`impute.clear_sky`**

1. The series needs a location (latitude and longitude in its metadata). `C(t)` is the
   Haurwitz clear-sky irradiance on a horizontal plane at the site at `t`; the sun is up at
   `t` when `C(t)` is at least `MIN_CLEAR_SKY` (20 W/m²).
2. With the sun down, the estimate is 0.
3. With the sun up, the shape is `S(t) = C(t) · r(t)`, where `r(t)` is the mean of
   `value / C` over the usable samples within half an interval of `t ± k` days,
   `k = 1 … days`, at which the sun is up. Dividing by the clear-sky curve takes the change
   of the day's length and of the sun's height out of the neighbours; the ratio keeps what
   the horizontal model does not know (tilt, orientation, the plant's size, shading at that
   hour). Without such a sample the timestamp stays as it is and counts as unrepaired.
4. The level of the day: over the usable samples of the same solar day as `t` (spec 043's
   `solar_day`) at which the sun is up and `S` exists, `A = Σ value / Σ S`, when those
   samples carry at least `MIN_DAY_SHARE` (20 %) of the day's `Σ S` over its sampling grid;
   otherwise `A = 1`. `A` is held between 0 and `MAX_LEVEL` (3). The estimate is `A · S(t)`.
5. The estimate is never below 0, and never above the plant's AC capacity or the series'
   physical maximum when the metadata has one.

**`impute.power_curve`**

6. Needs `context.wind_speed`; without it, `InvalidParams` ("needs the wind speed of the
   turbine"). The wind speed at a timestamp is the usable wind-speed sample within half an
   interval of it.
7. The curve is the turbine's own: every usable power sample handed to the step with a wind
   speed at its time is a pair; pairs are binned by wind speed in steps of `bin_width`; a bin
   with at least `min_bin` pairs has a centre, the median power of its pairs.
8. The estimate at `t` is the curve at the wind speed there: on the line between the centres
   of the two bins whose middles enclose the speed, the centre of the one bin when only the
   speed's own bin has one. No wind speed at `t`, or no centre to take: the timestamp stays
   and counts as unrepaired. The curve is not extended beyond the bins it has.
9. Estimates are held within the series' physical limits when the metadata has them.

**Both**

10. Estimates are of estimated quality; a value that is not finite is not written.
11. Errors (`InvalidParams`): no sampling interval; no location (clear_sky); `days` outside
    1 to 60; `bin_width` not above 0 or not finite; `min_bin` below 1; no wind speed
    (power_curve); a wind-speed frame that is not sorted; a sampling interval above half a
    day (clear_sky). *Edited during implementation: the last one was added. With fewer than
    two samples a day the reference "the same time a day away" is the timestamp's own
    neighbour, the case `impute.seasonal` refuses for its period (spec 061).*
12. The work for a gap is bounded as in spec 034 (`hope`), and `MAX_ADDED` holds.
13. **API margin** (`context_margin_ns`): clear_sky `days` days plus one day (the gap's own
    solar day) plus one interval; power_curve `POWER_CURVE_HISTORY` (30 days) before and
    after the window. The wind speed is read for the same span.
14. **API, wind speed**: the series must be the `power` member of exactly one `turbine`
    group that has a `wind_speed` member, in the caller's workspace; otherwise 422 with
    "the series is not the power member of a turbine group with a wind speed". The wind
    speed is read from the layer a dataset run reads that series from (the service's
    existing rule for group members), under the caller's tenant scope. The stored
    correction records the wind-speed series' id in its parameters as resolved
    (`wind_speed_series_id`), so that a later reader sees what the estimate came from; a
    client may not send that key. *Edited during implementation: what the text left open.
    In an `impute.precedence` the id is recorded on each `impute.power_curve` step. A client
    that sends the key gets 422 "wind_speed_series_id is set by the server and may not be
    sent", on any method and on any step. The computation looks the wind speed up again
    and fails the correction when the group has none any more (the 422's sentence) or
    another one than was recorded ("the wind speed of the turbine group changed since this
    was proposed; propose it again"), so that the recorded series is always the one read.
    The approval looks it up once more and is refused with 409 `wind_speed_changed` in the
    same two cases: a correction computed from series A does not enter the corrected layer
    when the group's wind speed is B at the time of the approval. That is a check at that
    time, not a lock: editing a group does not take the lock the approval holds, so a change
    of the group that lands between the lookup and the commit of the approval is not seen
    (open in `TASKS.md`). The preview route takes an operation, not a
    stored correction, so the preview a reviewer sees of a stored power curve is computed
    with the group's wind speed as it is now and may differ from the stored rows after
    such a change; that is the case the approval refuses. A correction stored without a
    recorded id is approved as before. The wind-speed series' coverage is held to
    `TABAYYUN_CORRECTION_MAX_ROWS` before it is read, like the series' own.*
15. A preview and an applied correction give the same values for the same window.

## Decisions

- **Horizontal clear-sky, learned ratio.** The plant's tilt and orientation are not in the
  metadata. The ratio to the horizontal curve at the same solar time on the neighbouring
  days carries them; the model only has to move the curve with the season.
- **The day's level comes from the day itself when enough of it is there**, which is what
  makes a three-hour gap on a cloudy day land at that day's level. A whole missing day gets
  the neighbours' level: nothing in the series knows that day's weather.
- **The turbine's own curve, not a manufacturer's.** As in spec 044 the data makes the
  curve; the medians ignore the stopped and derated points unless they are most of a bin.
- **One reference, named by role, in a `Context`**, not a list of frames: `impute.clear_sky`
  could later take an irradiance reference the same way.
- **No air-density correction and no wind direction**: the turbine group has neither yet
  (rest of S15-2).

## Acceptance criteria

- [x] On a synthetic PV plant (15 minutes, 30 days, a tilted-looking daily shape, a cloud
      factor per day, noise), `impute.clear_sky` fills a withheld three hours around noon on
      a cloudy day so that the day's energy is within 10 % of the truth, and
      `impute.like_day` on the same gap is worse (the test asserts the order).
- [x] A whole withheld day in a stretch of days of like weather comes back within 10 % of
      its energy; night samples are 0; nothing is above the capacity.
- [x] On a synthetic turbine (10 minutes, 60 days, a cubic curve to rated power, cut-in and
      cut-out, noise, some stopped hours), `impute.power_curve` fills a withheld day within
      10 % of its energy; a timestamp without wind speed stays unrepaired and is counted.
- [x] Both keep the property tests of the imputers (spec 034, 061), with a wind-speed frame
      in the generator's context for power_curve.
- [x] Every error of behaviour 11 is refused with a reason that names what is missing.
- [x] `METHODS` lists fourteen; both are steps of a precedence; the binding runs both from
      JSON, power_curve with a wind-speed table.
- [x] The corrections API previews and applies both; a series outside a turbine group gets
      the 422 of behaviour 14; the stored parameters name the wind-speed series; another
      tenant's or workspace's group is never used (a test).
- [x] The web form creates both and shows a stored one.
- [x] `docs/checks/catalogue.md` (repair table), `CHANGELOG.md` and spec 034's out-of-scope
      list say that the two exist.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`tabayyun-core`, `repair/tests/physics.rs`): the acceptance cases with fixed seeds;
`night_is_zero`; `the_day_level_needs_enough_of_the_day`; `the_ratio_follows_the_season`
(a gap in spring from reference days two months apart is not what the test asserts: the
references are neighbours, the test checks the day-length change over `days = 30`);
`no_location_is_refused`; `the_curve_is_not_extended`; `the_curve_ignores_a_few_stopped_points`;
`power_curve_as_a_precedence_step_then_linear`; parameter errors; the property tests; the
far-gap cost test for both.

Binding: both from JSON; power_curve without the table raises.

API (`api/tests`): margins; database tests for preview and apply of each, the 422s, the
recorded `wind_speed_series_id`, the tenant and workspace isolation of the group lookup.

Web: validation and request body for both; a stored correction of each renders.

## Out of scope

- Validation on PVDAQ and Kelmarsh data: the repository holds no copy of either and the
  tests are synthetic; the roadmap's "within 10 % of the withheld PVDAQ actual" stays an
  open item in `TASKS.md` until someone runs it on the real data.
- A tilted-plane or transposition model; an irradiance reference for the PV estimate.
- Air-density normalisation, sector exclusion, a manufacturer's curve (rest of S15-2).
- Estimation presets that use the two methods.

## Implementation notes

What was built:

- `core/tabayyun-core/src/repair/clear_sky.rs` and `power_curve.rs`, registered in
  `repair/mod.rs` with `Context`, `repair_with` and the two `Op` variants; `METHODS` has
  fourteen names. `MIN_CLEAR_SKY`, `MIN_DAY_SHARE` and `MAX_LEVEL` are public constants of
  `repair`. Tests in `repair/tests/physics.rs`.
- **The ratio** `r(t)` is the seasonal profile of spec 061 (`reference.rs`) over the usable
  samples at which the sun is up, each as `value / C`, with a period of one day: one sample
  per reference day, the nearest within half an interval.
- **The day's sampling grid** (behaviour 4) starts at the solar day's start and steps by the
  series' interval. `Σ S` over it is taken at the grid points that have a shape, which are
  found from the neighbouring days' samples and not by walking the grid, so that a day costs
  what its neighbours hold. The day's own samples enter with `S` at their own timestamps.
  The level of a day is computed once per call and kept. All three sums are taken as shares
  of their largest term, so the level does not depend on the unit of the values.
- **The bounded work** (behaviour 12): with the sun up and no neighbour, `hope` answers with
  the earlier of the next neighbour that comes into reach and the next night. The next night
  is found by halving between a time with the sun up and the next time the sun is lowest
  (half a day after solar noon), at most 400 days ahead. Where the sun only grazes
  `MIN_CLEAR_SKY` around its lowest point (the edge of the polar day), a night of a few
  minutes can be missed: its timestamps are then counted as unrepaired, nothing wrong is
  written. Every night timestamp of a gap is an estimate (zero), so a gap of years on a fine
  rhythm reaches `MAX_ADDED` and is refused, as for `impute.linear`.
- **The curve** (behaviour 8) reads "the two bins whose middles enclose the speed" as the
  speed's own bin and its direct neighbour on the speed's side of the bin's middle. A speed
  whose own bin has no centre gets no estimate, also between two bins that have one. A bin's
  centre is the median as check 30 takes it (the middle element of the sorted powers, the
  upper one of two). Bins are numbered `floor(speed / bin_width)`; a speed beyond 2^52 bins
  has none.
- **Binding**: `tabayyun_core.repair(..., wind_speed=<table>, wind_speed_meta=<dict>)`; the
  native function takes `wind_speed_meta_json`. `validate_repair` runs the operation with a
  wind speed at each of its samples, so that it answers for the operation and its
  parameters; whether a series has a wind speed is the API's question.
- **API**: `services/turbine_wind.py` holds the lookup and the handling of the recorded key;
  `services/corrections.py` calls it in `params_in` (the refusal of the key), `propose` (the
  lookup and the record), `_plan` (the lookup for a preview and for the worker) and
  `_repair` (the key is taken out before the core sees the parameters). The wind speed is
  read from the raw layer over the span the operation reads, as a dataset run reads the
  members of a group, and is held to `TABAYYUN_CORRECTION_MAX_ROWS` like the series itself.
  The lookup filters the group, the power series and the wind-speed series on the scope's
  org and workspace, inside the org's row-level security.
- **Web**: the form offers both (thirteen operations: a precedence is not offered by the
  form), a stored power-curve correction links to the wind-speed series it was made from,
  and its preview and "propose again" leave the recorded key out.

Measured on the synthetic series of the acceptance tests (two seeds each, error of the
day's energy): clear_sky on three hours around noon of an overcast day 0.6 % and 0.3 %,
like_day on the same gap 28.8 % and 36.2 %; clear_sky on a whole day among days of like
weather 3.2 % and 1.0 %; power_curve on a withheld day 1.8 % and 0.4 %.

What was not verified:

- No real data: PVDAQ and Kelmarsh are not in the repository (see Out of scope). The 10 %
  of the roadmap is shown on synthetic series only.
- A repair flow (spec 059) validates its steps against a metadata that has a location, so
  a flow with a step `impute.clear_sky` or `impute.power_curve` can be saved and only the
  step's own parameters are judged then. A member series without a location, or outside a
  turbine group with a wind speed, fails that step when the flow runs. A test covers the
  validation; no test runs either method through a flow.
- Estimation presets do not use the two methods (Out of scope), so no substitution code is
  tied to them.
