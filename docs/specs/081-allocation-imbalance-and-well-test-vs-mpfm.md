# Spec 081 — Allocation imbalance and well-test-vs-MPFM checks with contractual tolerances

Sprint 17, story S17-3. Depends on: spec 008 (series groups), spec 011
(`tby.balance_residual`), spec 010 (`tby.redundant_disagreement`), research 05 §3
("Allocation imbalance", "Well test vs MPFM"). Packages: `core/tabayyun-core`
(`checks/allocation_imbalance.rs`, `checks/well_test_vs_mpfm.rs`, `checks/mod.rs`,
`registry.rs`), `core/tabayyun-py`, `api/` (catalogue counts only), `docs/`. No migration,
no new group kind, no new role, no API parameter shape. Check numbers 41 and 42 (check 40 is
the choke-vs-flow check of spec 077); the catalogue has 43 ids, 28 for a series and 15 for a
group. Spec 080 stays the `reconcile.balance` repair op of S17-2 part B (spec 079).

## Goal

Two oil-and-gas checks whose limit is **contractual**, not statistical. A contract fixes how
far the allocation of a field may miss the measured total (for example ±2 % of the allocated
volume) and how far a well test may differ from the well's multiphase flow meter (for
example ±5 %). The existing checks answer the other question — `tby.balance_residual` asks
whether an imbalance exceeds what the meters' uncertainty can explain (a 3 % bias at 2 %
tolerance hides inside 3 σ of three uncertain meters), and `tby.redundant_disagreement`
learns its tolerance from the data (no history, no tolerance; a plant-configured offset can
look like "usual spread"). These two checks apply the agreed percentage directly, from the
first sample on, and are silent when the field or the pair stays inside it.

## User story

As a production engineer I open the run report of a synthetic field whose wells allocate
100 m³/h against a 97 m³/h export meter and see the 3 % imbalance flagged at the field's
2 % contractual tolerance — and no finding once the contract allows 5 %. I see the well test
of well 7 reading 4 % away from its multiphase flow meter for six hours, flagged at a 2 %
agreement clause, with the direction (above/below) in the evidence.

## Interface

Both checks are cross-series checks on existing group kinds, so nothing changes in the API's
group validation, the database or the bindings beyond the catalogue counts. Group `params`
override the check's parameters key by key (`with_group_params`), as for every group check.
Bad parameters of a check's own configuration are `InvalidParams` at `Registry::validate`
time (`build_cross`); a group's `params` are merged and validated when the group runs, so an
invalid override is `InvalidParams` naming the group at run time.

### `tby.allocation_imbalance` (check 41)

Runs on `balance` groups: inputs are the allocated streams (wells, headers), the output is
the measured total (export meter, custody transfer). Per aligned bin (spec 008) where every
member has a value and Σin > 0: r = Σin − Σout and the imbalance share r / Σin. The bin is
flagged when **|r / Σin| > `tolerance`**, in either direction. There is no meter uncertainty
and no expected-loss band: this is the contractual limit, applied as written.

| Param | Default | Meaning |
|---|---|---|
| `tolerance` | `0.02` | allowed absolute imbalance share \|Σin − Σout\| / Σin as a fraction (0.02 is 2 %); finite, above 0. Research 05 §3 quotes 1–2 % for MPFM against a sales meter and 5–10 % as the industry's wider figure |
| `min_duration` | `"1h"` | shortest violation reported; shorter runs dropped, closer runs merge (`cross::episodes`) |
| `grid` | `"auto"` | alignment grid: the coarsest expected interval, or a duration |
| `severity` | `medium` | the findings' severity |

- Bins where a member is missing or Σin ≤ 0 (a shut-in field has no allocation to judge) do
  not count and break a run.
- One finding per episode on the first input member: dimension `consistency`, severity
  `severity`, window the episode's, `affected_fraction` its share of the evaluation window.
- `summary`: `Allocation <group> does not close for <duration>: inputs exceed outputs by
  <x> % (tolerance <t> %)` (the direction reads `outputs exceed inputs` when the mean share
  is negative; x and t are percentages, three significant digits).
- `evidence`: the group's base keys (`group_id`, `group_name`, `members`), `inputs`,
  `outputs`, `tolerance`, `imbalance_mean` (the episode's mean signed share), 
  `max_abs_imbalance` (largest |share| in the episode), `direction`
  (`inputs_exceed_outputs` or `outputs_exceed_inputs`), `duration_ns`, `n_points`.
- Metric per UTC day on the first input, named after the group: `imbalance_mean:<group>` (the
  day's mean signed share).

`tby.balance_residual` keeps running on the same group by default: it judges the residual
against the expected loss band and the meter uncertainty, this check against the contractual
tolerance. They answer different questions and may both fire on one episode; a suite can
disable either.

### `tby.well_test_vs_mpfm` (check 42)

Runs on `redundant` groups whose members are two (or more) measurements of the same rate: a
well test and the well's multiphase flow meter (MPFM), or any pair a contract holds to a
percentage. Per aligned bin where at least two members have a value, each present member is
compared with the mean of the **other** present members, relative to that mean:

d_j = |x_j − ref_j| / |ref_j|, ref_j = mean of the other present members.

For a pair this is each reading against the other (100 and 103 bbl/d give 3.0 % and 2.9 %);
for three members it leaves out the candidate, so one bad channel cannot drag the reference
towards itself. The bin is flagged when the largest d_j exceeds `tolerance_pct`. Bins whose
mean magnitude is below `min_rate`, and bins whose mean is exactly zero, are not judged (a
shut-in well has no rate to compare relatively); a member whose reference is exactly zero
carries no deviation for that bin.

| Param | Default | Meaning |
|---|---|---|
| `tolerance_pct` | `5.0` | allowed relative deviation, in percent; finite, above 0. Research 05 §3 quotes 2.5–5 % liquid and 5 % gas for a well test against an MPFM |
| `min_rate` | `0.0` | bins whose mean magnitude is below this are not judged; finite, 0 or more |
| `min_duration` | `"1h"` | shortest disagreement reported; shorter runs dropped, closer runs merge (`cross::episodes`) |
| `grid` | `"auto"` | alignment grid: the coarsest expected interval, or a duration |
| `severity` | `medium` | the findings' severity |

- A bin's **suspect** is set when three or more members are present and exactly one exceeds
  the tolerance; a pair names none (`suspect` null). An episode's suspect is the member that
  was the bin's suspect in at least 80 % of the episode's bins.
- One finding per episode: on the suspect when named, else on the first member (a pair, or
  an episode in which no single member was the suspect in 80 % of its bins). Dimension
  `accuracy`, severity `severity`, window the episode's, `affected_fraction` its share of
  the evaluation window. The evidence describes the reported member: the suspect, else the
  member with the largest mean deviation in the episode.
- `summary`: `<member> reads up to <x> % above the other members for <duration> (tolerance
  <t> %)` (or `below`) when a suspect is named; `<a> and <b> differ by up to <x> % for <duration>
  (tolerance <t> %); cannot tell which is off` for a pair; `<a>/<b>/<c> differ by up to <x> %
  for <duration> (tolerance <t> %); no single member stands out` otherwise.
- `evidence`: the group's base keys, `suspect` (id or null), `tolerance_pct`, `min_rate`,
  `max_deviation_pct` and `mean_deviation_pct` (of the reported member), `direction`
  (`above` or `below` the others), `duration_ns`, `n_points`.
- Metric per member and UTC day, named after the group: `max_deviation_pct:<group>` (the
  largest deviation of the day, in percent).

`tby.redundant_disagreement` keeps running on the same group by default with its learned
tolerance: this check is the contractual percentage, independent of the baseline.

## Tests

Core unit tests (`checks::allocation_imbalance::tests`, `checks::well_test_vs_mpfm::tests`):
the acceptance scenarios (two wells of 50 m³/h against a 97 m³/h export meter: 3 % flagged
at a 2 % tolerance and silent at 5 %; a well test 3 % above its MPFM flagged at 2 % and
silent at 5 %), both directions, short runs dropped and close runs merged, missing members
and idle members skipped, `min_rate`, three members naming the suspect, bad parameters
(`InvalidParams` with the message), and the registry running each check on its own group
kind only. Registry catalogue count 43 (28 series, 15 group). Bindings test
(`test_check_catalogue_and_validate_configs`) checks both default objects and the catalogue
len; API tests `test_suites_api.py` and `test_plugins_runs.py` count 43 (44 with a plugin).
Both checks have a kernel-benchmark fixture in `benches/support/fixture.rs`
(`every_check_is_benchmarked_or_listed`).

## Docs

`docs/checks/catalogue.md`: title, the overview counts, rows 41 and 42, sections 41 and 42,
the repair table (no repair for either; triage decides). `docs/detection-benchmark.md`: the
count of checks with a scenario (neither has one; group scenarios stay a follow-up).
`TASKS.md` (Sprint 17 entry with the done-when met), `CHANGELOG.md`, the sprint table.

## Open

- Benchmark scenarios for both checks (they need a synthetic group fixture) — follow-up in
  `TASKS.md` with the other group scenarios.
- A group role naming which member is the well test and which the MPFM (a named direction in
  the summary) needs a migration and waits for a story that asks for it; the check reports
  the direction relative to the others instead.
