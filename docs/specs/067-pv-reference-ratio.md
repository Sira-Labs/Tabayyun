# Spec 067 — Check 35: `energy.pv.reference_ratio`, soiling and pyranometer drift against a reference

Sprint 15, story S15-1 (second part). Depends on: spec 043 (irradiance units, the site's
location in series metadata, ADR-0022) and spec 064 (checks 31 and 32 of the PV pack).
Packages: `core/tabayyun-core` (`checks/reference_ratio.rs`, `cross.rs`, `registry.rs`),
`core/tabayyun-py`, `api/` (group kind `reference`, migration 0033), `docs/`.

## Goal

A plant's irradiance sensor is compared with a reference irradiance series beside it — a
second, clean sensor or a satellite-derived series of the same quantity. Dust on the dome
(soiling) shows as a loss against the clean days that is recovered at a cleaning; a sensor
that gains or loses sensitivity (pyranometer drift) shows as a slow change that never
recovers. One new cross-series check, 35, makes both findings on a `reference` group.

## User story

As a PV performance engineer I see the days my plant's pyranometer has drifted away from
the reference instead of reading it as weather, and a soiling loss that is worth a cleaning,
so that I do not correct a clean plant or compute performance ratios from a dirty sensor.

## Interface

### Group kind `reference`

A `reference` group names two irradiance series of the same quantity: `plant` (exactly one,
the plant's own instrument) and `reference` (exactly one, the reference measurement of the
same component). No optional members. API kind `reference`, roles `plant` and `reference`
(migration 0033); which roles a kind takes, and how many of each, is checked by the service
and the core as for the other kinds.

### `energy.pv.reference_ratio` (check 35; cross check, kind `reference`; consistency, medium)

| Param | Default | Meaning |
|---|---|---|
| `min_irradiance` | `100.0` | W/m²; the reference of a pair must be at least this (and above 0); the plant value above 0 |
| `min_pairs` | `6` | usable pairs a judged solar day needs |
| `soiling_loss` | `0.03` | relative loss below the clean level of its cycle that flags a day |
| `recovery_gain` | `0.01` | rise of the daily ratio over the previous judged day that counts as a cleaning |
| `min_days` | `7` | judged days a soiling episode needs |
| `drift_change` | `0.02` | absolute change of the daily ratio over the window that counts as drift, in ratio points (0.02 = 2 %) |
| `drift_min_days` | `28` | judged days the drift rule needs |
| `severity` | `medium` | |

Both members must be in W/m² (the spellings of check 27) and have usable samples there;
otherwise the check is skipped for the group, naming the member and its unit. When both
members carry `irradiance_component` metadata and the two differ (a GHI sensor against a
POA reference), the check is skipped for the group with "plant measures ghi, reference
poa". A missing component on one or both is not a mismatch.

Pairs: the two members aligned on the common grid of spec 008 (the coarsest expected
interval of the two); a bin counts as a pair when both sides are finite, the reference is
at least `min_irradiance` and above 0 and the plant value is above 0. The site's location is the plant
member's (else the reference's); days are solar days of the site (UTC days shifted by
`longitude / 15` hours, as checks 28 and 29), or UTC days when neither member has one.

Daily ratio `q_d`: the sum of the plant values over the sum of the reference values of the
day's pairs. A solar day is judged when it has at least `min_pairs` pairs and its ratio is
finite (samples near the `f64` range overflow the sums; such a day is dropped).

Rules:

- **Cleaning.** A judged day whose ratio is at least `recovery_gain` above the previous
  judged day opens a new cycle. The clean level of a cycle is the largest daily ratio seen
  in it so far (the window's first judged day opens the first cycle).
- `soiling`: a judged day whose ratio is at or below `clean_level × (1 − soiling_loss)` is
  flagged. A run of flagged judged days inside one cycle is an episode; an episode of at
  least `min_days` judged days is one finding with `rule` (`soiling`), `days`, `clean_ratio`
  (the clean level of the cycle at the worst day), `worst_ratio` (the smallest ratio of the
  episode), `worst_day`, `loss_pct` (100 × (clean − worst) / clean), `limit_pct`
  (`soiling_loss` × 100), `from`, `to` (start of the first and end of the last solar day).
- `pyranometer_drift`: over all judged days of the window, when there are at least
  `drift_min_days` of them, no day opened a new cycle (no cleaning: the change never
  recovered) and no `soiling` episode was reported, the Theil–Sen slope of the daily ratio
  over time gives the change `slope × (last day − first day)`; an absolute change of at
  least `drift_change` is one finding with `rule` (`pyranometer_drift`), `days`,
  `slope_per_day` (ratio per day), `change_pct`, `first_ratio`, `last_ratio`, `limit_pct`
  (`drift_change` × 100), `from`, `to`. A window that reports a soiling episode is not also
  reported as drift: a loss of `soiling_loss` or more that lasts `min_days` is soiling, a
  slower monotone change is drift.

Metric per judged day: `ratio` (at the start of the solar day). Findings are attached to
the `plant` member; every finding carries `group_id`, `group_name` and `members` in its
evidence (spec 008).

Registration: the id is in `cross_builtin_ids` after `energy.wind.icing`, in
`build_cross` and `defaults`; the core catalogue has 37 ids (28 series, 9 group).

## Behaviour

1. Unit and component are checked before any day is built; a mismatch skips the group and
   names the member and its unit, as check 27 skips its group.
2. Values used in a pair are usable samples only (quality good or estimated, as in the
   other checks of the pack); the alignment is the one of spec 008, so a member sampled at
   offset timestamps lands in the same bin.
3. A day without pairs, or with fewer than `min_pairs`, is not judged: no ratio, no
   `ratio` metric, and a soiling run passes over it as if the day were absent.
4. Parameters: `min_irradiance` a number of 0 or more; `min_pairs` at least 1; `soiling_loss`
   and `drift_change` numbers above 0 and at most 1; `recovery_gain` a number above 0;
   `min_days` and `drift_min_days` at least 2; refused as `InvalidParams` when the check is
   saved or the group runs.
5. The check puts `ctx.window.overlap_fraction` into `score_impact` and uses the normalized
   members (sorted, duplicates removed, NaN kept).

## Acceptance criteria

- [x] A plant sensor that equals 0.98 of the reference every day gives no finding and a
      `ratio` metric of 0.98; a ratio that drifts linearly from 1.0 to 0.98 over 40 days
      gives one `pyranometer_drift` finding with `change_pct` near −2 and `days` 40.
- [x] A ratio that drops from 1.0 to 0.95 within the first days of a cycle, stays there for
      10 judged days and returns to 1.0 at a cleaning day gives one `soiling` finding with
      `loss_pct` near 5, `days` 10 and `worst_ratio` near 0.95, and no drift finding.
- [x] A loss of 0.02 (below `soiling_loss`) over 6 days gives no soiling finding; a loss of
      0.05 lasting fewer than `min_days` judged days gives none either.
- [x] A window shorter than `drift_min_days` judged days, or a linear change below
      `drift_change`, gives no drift finding; a change that recovers at a cleaning is not
      drift (it is a soiling episode when large enough).
- [x] Days without pairs, or with fewer than `min_pairs` pairs, have no `ratio` metric and
      do not break a soiling run; two members with a different sampling interval align on
      the coarser one.
- [x] A member in kW/m² or without a unit is skipped with its reason; a GHI plant against a
      POA reference is skipped with "plant measures ghi, reference poa"; a group without a
      location uses UTC days and one at longitude 150°E gives the same solar days as one at
      0° for the same local curves; refused parameters are `InvalidParams`.
- [x] The registry lists the id; the catalogue count is 37 (28 series, 9 group); a
      `reference` group is validated in the core range (`plant` and `reference` exactly
      once, no other role) and the API creates, reads and updates one (migration 0033).
- [x] Catalogue row 35 is ✅ with params, evidence and metrics; TASKS.md, CHANGELOG and
      `docs/roadmap/roadmap.md` name the spec.

## Measurement

No public reference pair was fetched in the build environment (PVDAQ and a satellite
reference are multi-GB downloads): all tests are synthetic (a clear-sky site and a plain
daily curve). The defaults follow pvanalytics' soiling defaults (a 3 % loss over a week)
and are not tuned against measured plant data; measuring a public plant against a
satellite reference stays an open task of S15-1.

## Test cases

Core: `checks::reference_ratio::tests` (one test per criterion, `bad_params_are_invalid`,
registry), `cross::tests` (the `reference` group's roles), `registry::tests` (catalogue
counts). Bindings: `test_check_catalogue_and_validate_configs` (counts) and
`test_spec_067_reference_ratio_runs`. API: `test_groups_api` (a reference group, its bad
roles), `test_migrations` (0033), `test_suites_api` (a bad parameter of the id).

## Out of scope

- The performance ratio against the reference and its gap sensitivity (the rest of
  S15-1): a `power` member, `ac_capacity` and a daily PR belong in a third spec.
- A reference derived from a satellite service itself: the reference is a series in the
  workspace, loaded by whatever connector the operator uses.
- A repair for soiling or drift (no `impute` operation): triage decides (clean, recalibrate
  or accept).
