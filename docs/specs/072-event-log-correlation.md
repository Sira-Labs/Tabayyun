# Spec 072 — Check 39: `energy.wind.event_log`, matching a turbine's stoppages against its event log

Sprint 15, story S15-2 (last part: event-log correlation, after spec 065, spec 069 and spec
071). Depends on: spec 008 (series groups, alignment), spec 065 (turbine groups, the icing
signature), spec 069 (optional roles of a turbine group) and ADR-0023; records its design
decisions in ADR-0029. Packages:
`core/tabayyun-core` (`checks/event_log.rs`, `cross.rs`, `registry.rs`), `core/tabayyun-cli`,
`core/tabayyun-py`, `api/` (role `event_log`, migration 0036), `docs/`.

## Goal

A turbine that stands still while the wind is inside its operating range is a stoppage. How a
turbine controller explains one is its **event log**: a sparse series that records an event
code at the instant something happens (an alarm, a stop, a maintenance state). The catalogue
names "stoppages without a matching status code" and leaves "event-log correlation" to
S15-2; a sampled status series (role `status`, spec 069) is read per bin for the IEC filter
and is no log. This spec gives a turbine group a member of its own for the log (role
`event_log`) and adds check 39 `energy.wind.event_log`, which matches every stoppage episode
against the log: a stoppage the log explains is left out, one the log has no entry for is a
finding (`unlogged_stop`), and a cold one is an icing stoppage without a log entry
(`unlogged_icing`).

## User story

As a wind performance engineer I give a turbine group the controller's event log so that a
stoppage the log recorded is not reported as unexplained, and a stoppage the log has no
entry for is, so that I can tell an accounted outage from a gap in the plant's records.

## Interface

### Group member `event_log` (kind `turbine`; optional, at most one, new in this spec)

A series whose usable samples are the log's entries: each sample is one event, at the
sample's own timestamp, with its code as the value (an integer, compared in the integer
domain; a finite sample whose value is not integral is no event). The series is **not**
aligned into bins and carries no unit (`None` or blank); a unit skips the check naming the
member and its unit.

`turbine` groups keep exactly one `power` and one `wind_speed`; `temperature`, `air_pressure`,
`wind_direction`, `status` and `event_log` are optional and ignored by the checks that do
not read them. The API accepts the role (migration 0036 replaces the role check constraint,
keeping every role of 0033 and 0034, and refuses to downgrade while a member has it).

### `energy.wind.event_log` (check 39; cross check, kind `turbine`; plausibility, low)

Needs, as check 34: `power` in a unit of power, `wind_speed` in m/s (`m/s`, `m s-1`),
optionally `temperature` in °C, and the `event_log`. A missing log with data skips the group
with "no event log in the group"; a unit that does not fit skips the group naming the member
and its unit, as check 34 does.

| Param | Default | Meaning |
|---|---|---|
| `temp_max` | `0` | temperature at or below which a stoppage's mean is cold, °C |
| `zero_power` | `0.01` | power at or below this share of rated power counts as none |
| `bin_width` | `0.5` | width of a wind-speed bin, m/s |
| `min_bin` | `20` | points a bin needs to have a centre |
| `min_duration` | `"30m"` | shortest stoppage; empty: one bin |
| `match_before` | `"15m"` | an event explains an episode at most this long before its start |
| `match_after` | `"15m"` | … or at most this long after its end |
| `codes` | `[]` | event codes that explain an episode; empty: any event |
| `severity` | `low` | |

The group's params (`rated_power`, `cut_in` default 3 m/s, `cut_out` default 25 m/s) apply
as in check 30.

Algorithm, on the aligned grid of the power and wind-speed members (spec 008):

- The turbine's own curve: wind speeds are binned in `bin_width` steps over the points
  on the grid; a bin with at least `min_bin` points has a centre, the median power of its
  points (as checks 30 and 34 build it).
- A grid point is a **stop point** when its power is usable and at or below `zero_power` ×
  rated power, its wind speed is inside `[cut_in, cut_out]` and the centre of its wind-speed
  bin is above `zero_power` × rated power — a bin whose centre gives no power expects none
  there (a low-wind bin of an idling turbine), so a point in it is no stoppage. A point whose
  power sample is `estimated` counts as flagged (ADR-0023): it stays on the grid, gives no
  finding, ends a run (`cross::runs`) and is in no episode's minutes; a power sample of
  quality `uncertain` or `bad` is not usable and is not on the grid.
- Consecutive stop points, unflagged, at the grid interval give an **episode** of at least
  `min_duration`, its window `[first point, last point + grid)`.
- **Matching:** the log explains an episode when one of its usable samples (quality good or
  estimated) has an integer value that is in `codes` (any code when `codes` is empty) and a
  timestamp within `[start − match_before, end + match_after]`, both ends inclusive. The log
  is read as it is: samples are never averaged or binned, and a sample at another timestamp
  is no near miss — `match_before` and `match_after` are the whole allowance.
- **Cold:** when the group has a temperature member with data, the episode's temperature is
  the mean of that member's usable samples with timestamps inside the episode's window (the
  temperature is not put on the grid). An episode whose mean is at or below `temp_max` is an
  icing stoppage; without a temperature member (or its data) no episode is cold.
- An explained episode gives no finding. An episode the log does not explain gives one
  finding on the power series, with `rule` `unlogged_icing` when it is cold and `unlogged_stop`
  otherwise.

Summary: "<power> gives no power for <duration> from <start> at a mean wind speed of <w>
m/s (inside the turbine's range of <cut_in> to <cut_out> m/s): a stoppage the event log has
no entry for", and for `unlogged_icing` " … in the cold (mean <t> °C): an icing stoppage the
event log has no entry for".

Evidence, with the group's base keys (`group_id`, `group_name`, `members`): `rule`
(`unlogged_stop`, `unlogged_icing`), `samples`, `from`, `to`, `rated_power`, `cut_in`,
`cut_out`, `wind_speed_mean`, `match_before`, `match_after`, `codes`, `nearby_codes` (the
distinct codes of the log's usable samples inside the match window, sorted; empty when
none), and for `unlogged_icing` `temperature_mean` and `temp_max`.

Metrics per UTC day on the power series: `logged_minutes` (stop points of episodes the log
explains, times the grid) and `unlogged_minutes` (stop points of episodes it does not).

Registration: the id is in `cross_builtin_ids` after `tby.statistics_channels`, in
`build_cross`, `validate` and `defaults`; the core catalogue has 41 ids (28 series, 13
group).

## Behaviour

1. Parameters: `temp_max` a finite number; `zero_power` 0 or more and below 1; `bin_width` a
   number above 0; `min_bin` at least 1; `min_duration`, `match_before` and `match_after`
   durations (`"15m"`); `codes` a list of integers; refused as `InvalidParams` naming the
   group when the check is saved or the group runs.
2. Required members first (power, wind speed), then the units in the order power, wind
   speed, log, temperature, then the log's data ("no event log in the group"), then the
   grid; a turbine that never gave power has no rated power and gives no output.
3. `codes` is a narrowing: empty means any event in the window explains the episode; a
   non-empty list counts only those codes, and the other codes of the window are reported in
   `nearby_codes` for the reader.
4. The check puts `ctx.window.overlap_fraction` into `score_impact` and uses the normalized
   members (sorted, duplicates removed, NaN kept); the log is not normalized — two codes at
   the same timestamp stay two events.
5. An episode all of whose points lie in one UTC day counts to that day; an episode over a
   day boundary counts each point to its own day (the day is the point's timestamp).

## Acceptance criteria

- [x] A turbine on its curve through the week gives no finding (`logged_minutes` and
  `unlogged_minutes` 0 for every day), also where the wind dips into the low-wind bins
  whose centre gives no power.
- [x] A three-hour stop (wind 9 m/s, power 0) gives one `unlogged_stop` finding on the power
  series over exactly the episode with `samples` 18, `from`, `to`, `wind_speed_mean` 9,
  `rated_power`, `cut_in` 3, `cut_out` 25, `codes` `[]`, `nearby_codes` `[]`, and 180
  `unlogged_minutes` on that day.
- [x] The same stop with a log sample (code 12) 10 minutes before its start gives no finding
  and 180 `logged_minutes`; an event 20 minutes before gives the finding again with
  `nearby_codes` `[]`; a `match_before` of `30m` explains it.
- [x] With `codes` `[12]` an event of code 4 inside the episode explains nothing
  (`nearby_codes` `[4]`); with `codes` `[]` the same event explains it.
- [x] With a temperature of −4 °C the episode is `unlogged_icing` with `temperature_mean`
  −4, `temp_max` 0; with 5 °C it is `unlogged_stop` without `temperature_mean`; without a
  temperature member the episode is `unlogged_stop`.
- [x] A power sample of quality `estimated` in the stop gives no finding and splits the run;
  a log sample of quality `bad` or a non-integral value (9.5) is no event; a log with a unit
  (`s`) skips the group with "… is in s, not a code (no unit)"; a group without a log (or
  with a log without data) skips with "no event log in the group".
- [x] `cut_out` 8 m/s (wind 9 outside the range), a `zero_power` of 0, `min_duration` `4h`
  and a `match_before` shorter than the gap each change the finding as stated; a `codes`
  that is not a list of integers is refused naming the group.
- [x] The API accepts a turbine group with an `event_log` member, refuses a second one, and
  migration 0036 lets the role through and refuses to downgrade while one exists.
- [x] `cargo test -p tabayyun-core`, the Python bindings' catalogue test and the API's
  catalogue and group tests pass with 41 ids (28 series, 13 group); `cargo fmt --check`,
  `cargo clippy --all-targets -D warnings`, `uv run ruff`, `uv run mypy` clean.

## Test cases

Unit (`core/tabayyun-core`, `checks::event_log::tests`): the week-long turbine builder of
`wind_icing.rs` in its own module; `a_turbine_on_its_curve_passes`,
`a_three_hour_stop_without_a_log_entry_gives_one_unlogged_stop`,
`an_event_inside_the_window_explains_the_stop`,
`codes_narrow_which_events_explain_an_episode`,
`a_cold_stop_is_unlogged_icing_with_its_mean_temperature`,
`a_marked_power_sample_ends_a_run_and_bad_or_fractional_log_samples_are_no_event`,
`a_log_with_a_unit_and_a_group_without_a_log_are_skipped`,
`cut_out_zero_power_min_duration_and_match_before_change_the_finding`,
`bad_params_are_refused_naming_the_group`; `cross.rs`: the turbine role rules with
`event_log` and its optionality; `registry.rs`: the catalogue count and the turbine-kind
checks.

Bindings (`core/tabayyun-py/tests/test_bindings.py`): the catalogue count 41 (28 series, 13
group), the defaults of `energy.wind.event_log`, and an `event_log` member through
`run_checks_multi`.

Integration (`api/tests/db/test_groups_api.py`, `test_migrations.py`,
`test_suites_api.py`, `test_plugins_runs.py`, `test_rescoring.py`): a turbine group with an
`event_log` member stored, read and patched; a second `event_log` refused; 0036 up and down
to 0035, which refuses while one exists; the catalogue counts 41 (28 + 13) and 42 with a
plugin.

## Out of scope

- A text message per event code (the log stores numbers; a mapping lives with the source).
- Matching check 34's `icing_derate` episodes or check 30's `off_curve` points (S15-2 is
  closed with the stoppage and icing correlation; a follow-up may name more).
- Reading a status series as a log (role `status` stays the IEC filter's, spec 069).
- The console (no web change; the core and the API surface only).
