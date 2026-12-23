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

def suggest(rule, current, false_positive_stats, all_stats, confirmed_stats) -> Suggested | None
```

`RULES` lists the checks for which this is sound. A check is in it only if one numeric
parameter decides alone whether a finding is raised and every finding's evidence holds the
statistic that parameter is compared with. The implementation decides the list from the
checks as they are and records it in this spec; `tby.spikes` and `tby.flatline` are expected
to be in it.

### API

- `GET /api/series/{id}/threshold-suggestions` and the suggestion object gain `suite`
  (`{id, name}` or null), `param`, `current_value`, `suggested_value`, `effect`,
  `acceptable` (bool).
- `GET /api/threshold-suggestions?status=open|dismissed|accepted|all&limit=&cursor=`
  (viewer): the workspace's suggestions, newest first, each with its series' id and name.
- `POST /api/threshold-suggestions/{id}/accept` (editor) `{note?}` → the suggestion,
  `accepted`. Errors: 404; 409 `not_open`; 422 `no_value` (the suggestion has none); 409
  `suite_gone`; 409 `stale` (the suite's value for this series is no longer
  `current_value`); 422 `too_many_rules` (the check already has 50); 422 `ambiguous_series`
  (behaviour 6).
- Audit: `threshold_suggestion.accepted` (series, check, param, from, to, suite) and the
  suite's ordinary update event.

### Web

- The series page's suggestions list each one's parameter, current and suggested value and
  effect in words, with Accept (editors; a confirmation that names the suite and says the
  rule is for this series only) beside Dismiss. A suggestion without a value reads as today.
- A workspace page "Suggestions" (linked from the findings inbox) lists the open ones by
  series with the same actions.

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
4. **Effect.** Over the series' findings of that check from the suite's runs in the window:
   `findings` (how many), `silenced` (how many the suggested value would not raise),
   `silenced_confirmed` (how many of those have an approved correction that answered them).
5. **The job** (spec 039's `refresh`) fills and refreshes these fields for open suggestions
   and leaves decided ones alone. A suggestion is `acceptable` when it is open, has a value
   and its suite exists.
6. **Accept** in one transaction, with the suite row locked: the check's entry in the suite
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
   rule gives no value.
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

- [ ] Three false-positive marks on `tby.spikes` findings of one series from a suite's runs
      make the job write a suggestion with `param`, `current_value`, `suggested_value`,
      `suite` and `effect`; a run of the suite after accepting it no longer raises those
      three findings on that series and still raises them on another series with the same
      data (a database test runs both).
- [ ] The same for `tby.flatline`, and for every other check in `RULES`.
- [ ] `suggest` is covered by unit tests: margin, cap, direction, no value when nothing
      would change, effect counts.
- [ ] Accept: each error of the interface has a test; the rule is first, keeps the earlier
      rule's params, and the suite still validates; a second accept is `not_open`; the audit
      events are written; a viewer cannot accept.
- [ ] A check outside `RULES`, a finding without a suite, a disabled or skipped check: the
      suggestion has no value and is not acceptable.
- [ ] Tenant isolation: a suggestion or suite of another org or workspace is 404; the RLS
      route test knows the new routes.
- [ ] The web shows value and effect, accepts with the confirmation, and lists the
      workspace's suggestions.
- [ ] The migration upgrades and downgrades; `make lint` and `make test` pass.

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
