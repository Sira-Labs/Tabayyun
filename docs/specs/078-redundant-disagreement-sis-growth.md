# Spec 078 — `tby.redundant_disagreement`: SIS discrepancy override and growing-deviation signature

Sprint 17, story S17-1. Depends on: research 05 §6 (redundant transmitters in safety loops),
spec 010 (`tby.redundant_disagreement`, whose out-of-scope note this story closes). Packages:
`core/tabayyun-core/src/checks/redundant_disagreement.rs`, `core/tabayyun-core/src/registry.rs`,
`docs/checks/catalogue.md`, `docs/`. No API, migration or binding change: the new parameters
travel in the group's `params` like the existing ones.

## Goal

The SIS of a safety loop has a discrepancy limit configured per voting set; when the plant
knows it, the check should judge with that limit instead of its learned tolerance. And a
channel does not fail suddenly: its deviation from its redundant partners grows for days or
weeks before it crosses the limit the SIS trips at. The check reports that growth as its own
finding, while the deviation is still below the limit, so the transmitter is calibrated before
the loop votes wrong or trips.

## User story

As an instrument engineer I enter the SIS discrepancy of loop PT-101 (1.2 bar) on the group;
two days later the run tells me PT-101C already drifts 0.8 bar away and will cross 1.2 bar in
about a day, instead of staying silent until the SIS itself raises the discrepancy alarm.

## Interface

`RedundantDisagreement` gains:

| Param | Default | Meaning |
|---|---|---|
| `sis_discrepancy` | — | the discrepancy limit configured in the SIS, absolute (engineering units); overrides the learned tolerance |
| `growth_window` | `24h` | trailing window a growing deviation is judged over; positive |
| `growth_min` | — | fitted growth of the absolute deviation over `growth_window` at which it is flagged; default a quarter of the effective tolerance |
| `growth_severity` | `medium` | severity of a growing-deviation finding |

Tolerance precedence becomes `tolerance`, else `sis_discrepancy`, else `tolerance_pct`, else
auto; `tolerance_source` in evidence now also reads `sis` (`param`, `sis`, `pct`, `auto`).
`sis_discrepancy`, `growth_window` and `growth_min` must be positive (`InvalidParams`, naming
the group, as the existing params are).

## Behaviour

1. **SIS discrepancy.** With `sis_discrepancy` set (and no explicit `tolerance`) the effective
   tolerance is that value and `tolerance_source` is `sis`. Everything the existing tolerance
   does (disagreement threshold, suspect share, episode size) uses it; the summary says
   `(tolerance 1.2 bar)` as before.
2. **Growing deviation.** For each member, a *quiet stretch* is a maximal run of bins in
   which at least two members are present, the member is present, and its absolute deviation
   is within the tolerance (a bin the check already reports as a disagreement ends the
   stretch). The signed deviation is `x − bin median` for three or more members and
   `A − B` for the first member of a pair; a pair is fitted once (its difference) and cannot
   name which member is off, like a disagreement of a pair. With three or more members a bin
   in which fewer than three members are present does not take part in the fit (it ends the
   stretch): the bin median of two values is the larger one, so the lower, healthy member
   would carry the whole difference and be named as the suspect while the drifting member
   shows 0; with two of three present the check cannot tell which of the two is off.
3. The fit uses the last `growth_window` of the stretch (the part of it the stretch covers;
   the stretch must cover at least half the window and hold at least 6 bins): Theil–Sen slope
   of the signed deviation against time in days (at most 200 evenly thinned bins), the fitted
   line through the medians of the two axes (`intercept = median(y) − slope × median(x)`).
   `growth` is the increase of the fitted absolute value from the start of the fitted window to
   its end, `|fit(end)| − |fit(start)|`.
4. A stretch is a **growing deviation** when `growth ≥ growth_min` (default 0.25 × the
   effective tolerance), `growth > 0` (the deviation moves away from zero, not back to it),
   and Kendall's τ between time and signed deviation has the sign of the slope and at least
   0.6 (a steady growth, not a daily swing: a sinusoid over a day has |τ| ≤ 0.53).
5. One finding per growing stretch, on the member (the first member for a pair), with window
   from the first fitted bin to the last bin plus the grid step, `growth_severity`, dimension
   `accuracy` and evidence: `rule` `growing_deviation`, `group_id`, `group_name`, `members`,
   `suspect` (series id or null for a pair), `tolerance`, `tolerance_source`, `growth_min`,
   `growth_source` (`param` or `fraction` of the tolerance), `growth_window_ns`, `growth`,
   `slope_per_day`, `tau`, `deviation` (the member's absolute deviation at the last bin),
   `max_abs_diff`, `mean_abs_diff`, `duration_ns`, `n_points`. Summary: "PT-101C drifts from
   PT-101A/PT-101B: deviation grows by 0.5 bar over 24h to 0.8 bar (tolerance 1.2 bar)"; for a
   pair "… and … drift apart: difference grows by …; cannot tell which is off". No metric of
   its own (the existing `max_abs_diff:<group>` metric line already shows the growth).
6. Nothing else changes: episodes of disagreement, suspects, the auto tolerance and the
   healthy readings of a channel that does not drift give the findings they gave before
   (a constant or slowly oscillating deviation is not a growing one).

## Acceptance criteria

- [x] 2oo3 synthetic: a channel drifting linearly 0.5 bar per day past the SIS discrepancy
      1.2 bar gets a `growing_deviation` finding (severity medium, on that channel) whose
      window ends before the first bin whose deviation exceeds the tolerance; the normal
      disagreement finding appears later on the same channel.
- [x] `sis_discrepancy: 1.2` sets the tolerance (`tolerance_source` `sis`) and suppresses a
      designed offset below it; an explicit `tolerance` still wins over it.
- [x] A healthy 2oo3 set with noise only, a set with a constant bias, and a pair with a daily
      phase difference produce no `growing_deviation` finding.
- [x] A pair whose difference grows (one member drifting, unknown which) gets one finding
      on the first member with `suspect` null.
- [x] `growth_min` set explicitly is used (`growth_source` `param`); a growth below it is
      silent; a fit shorter than half a `growth_window` is silent.
- [x] Bad `sis_discrepancy` (≤ 0), `growth_window` (0, unparseable) and `growth_min` (≤ 0)
      are `InvalidParams` naming the group.
- [x] `docs/checks/catalogue.md` row 23 and section 23 describe the params and the rule;
      `registry.rs` `AUTO_PARAMS` names `sis_discrepancy` and `growth_min`.

## Test cases

Unit (`checks::redundant_disagreement::tests`): `sis_discrepancy_sets_the_tolerance`,
`sis_discrepancy_leaves_room_for_tolerance`, `growing_channel_flagged_before_the_limit`,
`growth_silent_on_healthy_meters`, `growth_silent_on_a_daily_phase_difference`,
`growth_of_a_pair_names_no_suspect`, `growth_min_and_short_fit`,
`growth_ignores_a_stretch_with_a_missing_member`, `bad_params_are_invalid`,
`bad_growth_params_are_invalid`.

## Out of scope

- Separate SIS trip limits per voting channel or reading trip/shutdown states from the SIS.
- Meter class accuracy tables (S14-1 presets).
- Dashboard/chart display of a growing-deviation finding (console work, later).
