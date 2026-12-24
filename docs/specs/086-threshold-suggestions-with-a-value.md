# Spec 086 — Threshold suggestions with a value, and accepting one into a suite

Sprint 18, story S18-3. Depends on: spec 039 (the suggestion row per series and check, the
job, dismissing; its columns `param`, `current_value`, `suggested_value` are there and
empty), spec 029 (false-positive marks), spec 027 and spec 047 (suites, their checks'
`params` and rules per series, `thresholds` resolution), spec 035 (corrections that answer
a finding). Packages: `api/` (`services/suggestions.py`, a new `services/suggestion_values.py`,
`routers/suggestions.py`, migration 0040), `web/` (series page, a workspace page), `docs/`.

## Goal

A suggestion says what to change and by how much. For the checks whose findings carry the
measured statistic, the job computes the smallest loosening of one parameter that would not
have raised the findings a person marked as false positives, and says what that loosening
would cost: how many of the series' recent findings of that check it silences and how many
of those a person confirmed. An editor accepts it with one action, which writes a rule for
that one series into the suite the findings came from. Nothing changes without that action.

## User story

As a data engineer, I have dismissed the same spike finding on one noisy feeder three times.
The series page now says "tby.spikes: threshold 5 → 6.3 for this series; silences 4 of its
last 9 findings, none of them confirmed", and I accept it instead of opening the suite and
guessing.

## Interface

### Table (migration 0040)

`threshold_suggestions` gains `suite_id` (uuid FK `check_suites` ON DELETE SET NULL: the
suite the value was computed for) and `effect` (jsonb: `{"findings", "silenced",
"silenced_confirmed", "capped"}`); `status` also takes `accepted`. `param`, `current_value`
and `suggested_value` are filled where a value exists.

### Values (`services/suggestion_values.py`, pure)

```python
@dataclass(frozen=True)
class Rule:                      # one per supported check
    check_id: str
    param: str                   # the parameter that is loosened
    statistic: str               # the key of a finding's evidence that holds what was measured
    direction: Literal["raise", "lower"]   # which way loosens
    margin: float                # relative step beyond the strongest false positive
    limit: float                 # the most the parameter may move, as a factor of its current value
    compared_with: str           # the evidence key of the threshold the statistic was compared with
    kind: Literal["number", "integer", "duration"] = "number"   # how a suite stores the parameter
    inclusive: bool = False      # the check raises on `>=`: a statistic equal to the value still raises
    ceiling: float | None = None # a bound of the parameter itself (a share is at most 1)

def suggest(rule, current, false_positive_stats, all_stats, confirmed_stats) -> Suggested | None
```

Edited during implementation: `compared_with`, `kind`, `inclusive`, `ceiling` and, after review, `floor` (the parameter is
a floor under another threshold, as `min_gap` under `gap_factor` intervals) were added.
A check's findings come in more than one form (`tby.flatline` also reports a frozen series,
`tby.completeness` a low share), and only the form that carries both the statistic and the
threshold it was compared with is decided by the rule's parameter; `min_duration` and
`min_gap` are durations stored as text; `tby.flatline` compares with `>=`; `max_nan` is a
share.

`RULES` lists the checks for which this is sound. A check is in it only if one numeric
parameter decides alone whether a finding is raised and every finding's evidence holds the
statistic that parameter is compared with. The implementation decides the list from the
checks as they are and records it in this spec; `tby.spikes` and `tby.flatline` are expected
to be in it.

Edited during implementation: read literally, no check passes ("one parameter alone", "every
finding"): `tby.spikes` has a window and a width beside `t`, `tby.flatline` has `min_run`
beside `min_duration` and a second form of finding. The criterion that was applied: raising
the one parameter past a finding's statistic is enough to keep that finding from being raised
whatever the other parameters are, and a finding the parameter does not decide is told apart
by its evidence and left out of the computation. The list is under "Implementation notes".

### API

- `GET /api/series/{id}/threshold-suggestions` and the suggestion object gain `suite`
  (`{id, name}` or null), `param`, `current_value`, `suggested_value`, `effect`,
  `acceptable` (bool) and `series_name`; `status` also takes `accepted`.
- `GET /api/threshold-suggestions?status=open|dismissed|accepted|all&limit=&cursor=`
  (viewer): the workspace's suggestions, newest first, each with its series' id and name.
- `POST /api/threshold-suggestions/{id}/accept` (editor)
  `{suite_id, param, current_value, suggested_value, note?}` → the suggestion, `accepted`. Errors: 404; 409
  `not_open`; 422 `no_value` (the suggestion has none); 409 `suite_gone`; 409 `stale` (the
  suggestion's suite, `param`, `current_value` or `suggested_value` is no longer the one in
  the body, or
  the suite's value for this series is no longer `current_value`); 422 `too_many_rules` (the check already has 50); 422 `ambiguous_series`
  (behaviour 6); 422 `rule_refused` (edited during implementation: the suite's validation
  can refuse the changed checks for reasons of its own, such as an external id longer than
  a rule's `name` may be or a suite that grows past its size limit; that needs a code).
  Edited after review: the body carries the two values the editor saw and confirmed, both
  required (`current_value` may be null), compared under the suggestion's lock with the
  stored row as JSON values (numbers by value). Before, the accept wrote whatever
  `suggested_value` the row held then, which the job may have changed since the page was
  read. Unknown keys are refused (422).
  Edited after the second review: the body also carries `suite_id` (a UUID) and `param`,
  both required, compared the same way. The job takes the suite of the newest false
  positive, so a suggestion can move to another suite with the same values; the
  confirmation names the suite and the parameter, and the accept must write where and what
  was confirmed. The body now holds everything the confirmation names.
- Audit: `threshold_suggestion.accepted` (series, check, param, from, to, suite) and the
  suite's ordinary update event.

### Web

- The series page's suggestions list each one's parameter, current and suggested value and
  effect in words, with Accept (editors; a confirmation that names the suite and says the
  rule is for this series only) beside Dismiss. A suggestion without a value reads as today.
- A workspace page "Suggestions" (`/findings/suggestions`, linked from the findings inbox)
  lists the open ones by series with the same actions.

## Behaviour

1. **Which suite.** The suite of the newest false-positive finding's last run. A finding
   whose run had no suite (a one-off run) gives no suite; a suggestion without a suite has
   no value.
2. **Current value.** The parameter's value for this series in that suite as a run resolves
   it (spec 047: the first matching rule's params over the check's params over the check's
   default).
3. **Suggested value.** From the statistics of the false-positive findings of the window
   (spec 039's window) that came from runs of that suite: the strongest one, moved by
   `margin` in the loosening direction, so that none of them would be raised. Never more
   than `limit` times away from the current value: beyond that the value is the limit and
   `effect.capped` is true. A value that would equal the current one (already loose enough
   for every false positive, as after a change to the suite) gives no value.
   Edited during implementation, where the text left a case open: a false positive whose
   evidence is of a form the parameter does not decide is not used; a (capped) value that
   would silence none of the false positives gives no value, because accepting it would
   change nothing the person marked; a current value that is zero or negative gives none
   (a factor of it is no bound); where the stored value is no number (`auto`) the current
   value for the arithmetic is the threshold the newest false positive was compared with
   (its evidence holds it), and `current_value` stays the stored form; for `min_gap`, a
   floor under `gap_factor` intervals, it is the larger of the stored value and that
   threshold; in every other case it is the stored value alone (edited after review: a
   threshold a finding was once judged with must not widen the limit of a suite that was
   tightened since); the value is rounded
   in the loosening direction to three significant digits, a whole number, or a duration of
   whole minutes (from ten minutes on) or seconds.
4. **Effect.** Over the series' findings of that check from the suite's runs in the window:
   `findings` (how many), `silenced` (how many the suggested value would not raise),
   `silenced_confirmed` (how many of those have an approved correction that answered them).
   "From the suite's runs in the window" is read as: the finding's last run is a run of the
   suite created in the window. A finding without a usable statistic counts among
   `findings` and never as silenced (edited during implementation).
5. **The job** (spec 039's `refresh`) fills and refreshes these fields for open suggestions
   and leaves decided ones alone. A suggestion is `acceptable` when it is open, has a value
   and its suite exists.
6. **Accept** in one transaction, with the suggestion's row and then the suite's row locked.
   First the suite, the parameter and the two values of the request are compared with the
   suggestion's (edited after review, the suite and the parameter after the second one: a difference is `stale` and nothing is written; the page then reads the list
   again and the editor confirms the value that is there now). Then the check's entry in the suite
   gets a new first rule `{"where": {"name": <the series' external id>}, "params": {...}}`.
   Its params are the params of the rule that matched the series before (if any) with the
   suggested value laid over, so nothing that rule set is lost. A series whose external id
   holds `*` or `?`, or whose external id equals the name or external id of another series
   of the suite's dataset, is `ambiguous_series`: the rule would decide for more than that
   series. The changed checks go through `validate_checks`; the suggestion becomes
   `accepted` with `decided_by`, `decided_at`.
7. **After an accept** the pair (series, check) is treated as after a dismissal (spec 039):
   a new suggestion needs as many newer signals.
8. A check that is disabled in the suite, removed from it, or skipped for the series by a
   rule gives no value. Neither does a series that is no longer in the suite's dataset
   (edited during implementation: a rule for it would decide nothing); an accept in these
   cases is `stale`.
9. Nothing here changes a suite by itself, and no finding is hidden or re-scored by an
   accept: the next run uses the rule.

## Decisions

- **One parameter per check, a fixed table**, not a search over parameters: the editor must
  be able to see what will change and why.
- **The smallest loosening that silences the marked findings**, with the cost shown, not an
  optimiser: three marks are little evidence, and the editor decides.
- **A rule for the one series, not the suite's value**: the feedback was about this series
  (spec 047 exists for exactly this).
- **A cap** so that one extreme false positive cannot switch a check off through a
  suggestion.
- **No notification** in this spec; the workspace page is where open suggestions are seen.

## Acceptance criteria

- [x] Three false-positive marks on `tby.spikes` findings of one series from a suite's runs
      make the job write a suggestion with `param`, `current_value`, `suggested_value`,
      `suite` and `effect`; a run of the suite after accepting it no longer raises those
      three findings on that series and still raises them on another series with the same
      data (a database test runs both).
- [x] The same for `tby.flatline`, and for every other check in `RULES`.
- [x] `suggest` is covered by unit tests: margin, cap, direction, no value when nothing
      would change, effect counts.
- [x] Accept: each error of the interface has a test; the rule is first, keeps the earlier
      rule's params, and the suite still validates; a second accept is `not_open`; the audit
      events are written; a viewer cannot accept.
- [x] A check outside `RULES`, a finding without a suite, a disabled or skipped check: the
      suggestion has no value and is not acceptable.
- [x] Tenant isolation: a suggestion or suite of another org or workspace is 404; the RLS
      route test knows the new routes.
- [x] The web shows value and effect, accepts with the confirmation, and lists the
      workspace's suggestions.
- [x] The migration upgrades and downgrades; `make lint` and `make test` pass.

## Test cases

Unit (`api/tests/test_suggestion_values.py`): the cases above, per rule of `RULES` a test
that the statistic key exists in a finding the core produces for that check (so a renamed
evidence key breaks a test, not a suggestion).

Database (`api/tests/db/test_suggestions.py`, extended): the acceptance cases; `stale`
after the suite changed; `ambiguous_series`; `too_many_rules`; the job leaves decided
suggestions alone; pagination of the workspace list.

Web: the suggestion's words, Accept with confirmation and each error in words, the
workspace page.

## Out of scope

- Suggestions to tighten a check; values for checks with more than one deciding parameter,
  for group checks and for plugin checks.
- A notification or digest of new suggestions.
- Undo of an accept (the rule is edited in the suite like any other).
- Re-scoring past runs with the accepted value.

## Implementation notes

### `RULES`

| Check | Parameter | Statistic | Compared with | Direction | Margin | Limit | Stored as |
|---|---|---|---|---|---|---|---|
| `tby.spikes` | `t` | `peak_z` | `t` | raise | 5 % | 2× | number |
| `tby.flatline` | `min_duration` | `run_duration_ns` | `min_duration_ns` | raise | 5 % | 4× | duration (`84m`); raised on `>=` |
| `tby.completeness` | `min_gap` | `gap_duration_ns` | `gap_threshold_ns` | raise | 5 % | 4× | duration |
| `tby.value_type` | `max_nan` | `nan_ratio` | `max_nan` | raise | 5 % | 5×, at most 1 | number |

Both expected checks are in. What each rule does not cover, and what it can cost:

- `tby.spikes`: also the summary finding of a spiky series (its `peak_z` is the largest of
  all). A higher `t` can turn a run of hits that was too wide to be a spike into a narrower
  one that is: findings can appear that were not there. The marked ones cannot.
- `tby.flatline`: only the stuck-run finding. A frozen series (no `min_duration_ns` in its
  evidence) and the compression finding are not decided by `min_duration`. With fewer runs
  left, the "resting on the floor" rule can stop applying, so a floor run that was ignored
  can be reported.
- `tby.completeness`: only the gap findings; the finding about the window's completeness
  share has `min_completeness`. `min_gap` is a floor under `gap_factor` intervals, so the
  current value for the arithmetic is the larger threshold of the evidence.
- `tby.value_type`: the runs of NaN, which are raised all or none by the window's share;
  runs of infinite values have no parameter.

Checks left out, with the reason:

| Check | Reason |
|---|---|
| `tby.staleness` | `age_ns` is the age at the run, and grows until data arrives: a value computed from it is passed by the next run. One stale episode is also one finding, so three marks cannot come from it |
| `tby.latency` | fits (`sla` against `p95_ns`, `sla_ns` in the evidence); not included because no test data with ingest times was built for a suite's run. Could be added without a change to the core |
| `tby.rate_of_change` | fits on paper (`max_rate` against `peak_rate`, `limit` in the evidence), but the default limit is learned from the baseline: writing `max_rate` replaces a learned limit with a fixed one, which is more than loosening. Needs a decision |
| `tby.operational_range`, `tby.interpolation_artifacts` | `max_share` gates on the window's share while each finding is one episode, so a looser value silences every episode of the window at once; for the operational range the band's `k` decides as well |
| `tby.non_negative` | the evidence holds `min_observed`, which is compared with minus the tolerance: not the same quantity. Could be added with a rule that negates |
| `tby.level_drift` | one parameter (`k`), but the evidence holds the drift and the reference, not their ratio. Could be added with one evidence key (`drift_ratio`) |
| `tby.scale_shift` | the evidence holds the ratio and the candidate factor, not the relative distance `ratio_tol` is compared with. Could be added with one evidence key |
| `energy.pv.capacity_shift` | the evidence holds the change in percent, the parameter is a fraction; the steps are also found recursively, so a higher `min_change` can find other steps |
| `tby.quality_flags` | three limits, one per quality; which one depends on the finding |
| `tby.physical_range`, `energy.wind.speed_limits`, `energy.pv.irradiance_limits`, `energy.pv.clearsky` | limits of physics or of the series' metadata, two or more of them; a false positive there is a wrong limit, not a sensitivity |
| `tby.sampling_regularity`, `tby.resolution_loss`, `tby.noise_level`, `tby.distribution_drift`, `tby.changepoint`, `tby.seasonality_break`, `energy.metering.usage_plausibility`, `energy.pv.time_shift`, `energy.pv.clipping` | several parameters decide together, or the finding comes from a fit |
| `tby.timestamp_integrity` | no threshold |
| group checks, plugin checks | out of scope |

### What was built

- `services/suggestion_values.py` (pure): `Rule`, `RULES`, `suggest`, and the helpers that
  read a finding's statistic, parse and write a duration and say whether a value silences a
  statistic.
- `services/suggestions.py`: `refresh` computes suite, parameter, current and suggested value
  and effect for every qualifying pair and writes them with the counts (one update per
  suggestion; `updated` counts a changed value too); an accepted suggestion counts as a
  dismissal for behaviour 7; `accept`; `list_for_workspace`.
- The value is passed to the core's `validate_configs` together with the series' other
  parameters before it is stored. The core checks types only (it accepts `t: -1` and
  `max_nan: 1.5`), so the bounds are `suggest`'s: finite, positive, within `limit`, within
  64 bits, a share at most 1.
- **Accept, locks:** the suggestion's row is locked first, then the suite's (`FOR UPDATE`),
  in one transaction with the audit events. Under the suggestion's lock the request's
  `suite_id`, `param`, `current_value` and `suggested_value` are compared with the row's; under both locks the
  series' value in the suite is resolved again and compared with `current_value`; the changed checks go through
  `suites.patch_suite` and so through `validate_checks`. Two accepts at once: the second
  waits for the suggestion's lock and reads `accepted`. The suite API's own update locks
  the suite's row only (its `UPDATE`), never a suggestion, so it cannot wait in a circle
  with an accept; it reads the suite before it locks, so a `PATCH` that overlaps an accept
  writes its own whole list of checks last, as two overlapping `PATCH`es do. Deleting a
  suite sets `suite_id` to null on its suggestions, which would lock suite then suggestion:
  `suites.delete_suite` therefore locks those suggestions first, in ascending id order.
  The job locks every open suggestion it is going to update or delete in ascending id
  order before it writes one (after review: it wrote them in the order it read them, and
  could have held one row while a deletion held another); its update of a suggestion takes
  a key-share lock on the suite after that: the same order. The order, suggestions by id
  and then the suite, is stated in the docstring of `services/suggestions.py`.
- `routers/suggestions.py`: `GET /api/threshold-suggestions`, `POST …/accept`.
- Migration 0040. Its downgrade turns `accepted` into `dismissed` (the job treats them alike;
  who, when and the note stay) and drops the two columns.
- Web: `suggestions.ts` (types, words for value, effect and every error code),
  `pages/series/Suggestions.tsx` (the line with value, effect, Accept and Dismiss, used by
  both pages), `pages/findings/Suggestions.tsx` (`/findings/suggestions`), the link in the
  inbox. The confirmation is the app's `dialogs.confirm`, as for deleting a suite.

### Decisions that are not obvious

- **The audit event of the suite** is `suite.updated` with `{"checks": ["changed",
  "changed"], "from": "threshold_suggestion"}`, as the YAML route marks its own.
- **A suggestion whose check stopped running on the series keeps its suite** and has no
  value; one whose suite was deleted keeps its value until the next run of the job and is
  not acceptable (`suite_gone`).
- **Existing rows** get their value at the job's next run; the migration computes nothing.
- **A capped value is offered only if it silences at least one false positive.**
- **A refused decision is said by the list, not by the line** (after review): when somebody
  else decided the suggestion, the read that follows the refusal takes the line away. The
  words name the check (and on the workspace's page the series) and stay until a decision
  succeeds or the note of that suggestion is edited. The note and both buttons are locked
  while a decision is on its way.

### Not verified

- The pages in a browser: they were exercised in Vitest (jsdom) only, the confirmation as a
  replaced `dialogs.confirm`.
- The periodic task with values across orgs beyond what the existing task test covers: the
  value is computed inside `refresh`, which the database tests call per org.
- Deadlocks under load: the lock order is argued above. Tested: two accepts at once, and
  that the job takes its row locks in ascending id order (it holds no higher row while it
  waits for a lower one, and holds the lower one while it waits for a higher). Not run
  concurrently in a test: an accept or the job racing a suite's deletion.
- The job against a suite's deletion: a refresh that writes `suite_id` while that suite is
  being deleted fails on the foreign key and is logged by the task; the next run repairs it.
- Cost of the job on an org with many open suggestions: a handful of queries per suggestion,
  not measured.
- `tby.flatline` and `tby.completeness` on series whose interval is not a minute, and
  durations below ten seconds, beyond the unit tests of the rounding.
