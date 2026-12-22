# Spec 079 — `tby.balance_residual`: VDI 2048 covariance propagation, reconciliation and suspect ranking

Sprint 17, story S17-2 (part A). Depends on: research 05 §5, research 06 §6, spec 011
(`tby.balance_residual`, whose out-of-scope note on VDI 2048 this spec closes for the check).
Packages: `core/tabayyun-core/src/checks/balance_residual.rs`, `docs/checks/catalogue.md`,
`docs/`. No API, migration or binding change: the new parameter travels in the group's `params`
like the existing ones.

## Goal

Two members of a balance can share a systematic influence (the same pressure and temperature
compensation, a common calibration gas): their uncertainties are correlated, so the propagated
uncertainty of the residual is not the square root of the sum of squares. VDI 2048 also
reconciles the measured values against the closed balance: it computes for every member the
least-squares correction that closes the balance, how large that correction is relative to the
member's own uncertainty, and lists the members whose correction exceeds 1.96 times their
uncertainty as suspects. The check reports that reconciliation and the suspect ranking beside
the change-based suspect it already names.

## User story

As a pipeline engineer with a 1 % inlet meter and 1 % outlet meter that share one pressure
transmitter, I set `correlation` on the balance group; the check no longer calls a 3 % imbalance
a finding when the common mode explains it, and when a real imbalance is flagged its evidence
tells me the reconciled values that close the balance and ranks the meters by how large their
correction is in units of their own uncertainty.

## Interface

`BalanceResidual` gains one parameter:

| Param | Default | Meaning |
|---|---|---|
| `correlation` | 0 | correlation coefficient between any two members' standard uncertainties (a common systematic influence); a finite number in (−1, 1), and above −1/(m − 1) for a balance of m members |

Covariance matrix of a bin: σ_ii = σ_i², σ_ij = `correlation` · σ_i · σ_j for i ≠ j, with σ_i =
max(u_i · |x_i|, resolution_i) as in spec 011 and signs s_i = +1 for inputs, −1 for outputs.

- Propagated uncertainty: σ_r² = Σ_i Σ_j s_i s_j σ_ij.
- Reconciliation of the bin under the constraint sᵀx = 0 (VDI 2048, weighted least squares):
  w_i = Σ_j s_j σ_ij, correction δ_i = −w_i · r / σ_r², reconciled value x*_i = x_i + δ_i
  (Σ s_i x*_i = 0), standardised correction z_i = |δ_i| / σ_i, reduced uncertainty
  σ*_i = √(σ_i² − w_i² / σ_r²), χ² = r² / σ_r² (one redundancy for m members).
  With `correlation` = 0 this is δ_i = −s_i σ_i² r / σ_r², as for a diagonal covariance.

Evidence of an episode where at least one bin has σ_r > 0 adds (the existing keys stay):

| Key | Meaning |
|---|---|
| `correlation` | the parameter used |
| `chi2_mean`, `chi2_max` | mean and largest r² / σ_r² over the episode's bins |
| `suspect_ranking` | one object per member, sorted by mean standardised correction descending (ties in declaration order): `series_id`, `standardized_correction` (mean z_i over the episode's bins), `correction` (mean δ_i), `corrected_mean` (mean x*_i), `reduced_uncertainty` (mean σ*_i); numbers except `series_id` rounded to 3 decimals |
| `reconciliation_suspects` | the series ids whose mean standardised correction exceeds 1.96, in ranking order: the correction moves the reading by more than 1.96 times the meter's own standard uncertainty. The factor is the 95 % quantile of a standard normal applied to δ_i / σ_i, a conservative indicator rather than a test of the correction's own distribution (its standard deviation is \|w_i\| / σ_r ≤ σ_i, and with one constraint δ_i / σ_δ equals \|r\| / σ_r for every member) |

When no bin of the episode has σ_r > 0 the three keys are null (no correction exists).
The named `suspect` and the summary are unchanged: the change-over-time attribution of spec
011 still names who moved, the ranking says how much of the residual each meter's uncertainty
absorbs in the reconciliation.

## Behaviour

1. The correlation enters the propagated uncertainty of every bin: with ρ > 0 two members on
   opposite sides of the balance share a common error that cancels in the residual, so σ_r²
   falls by (1 − ρ) of their cross term; with ρ < 0 it rises. A violation that was flagged with
   independent meters can stay below k × σ_r with a negative correlation, and a loss band
   violation becomes visible with a positive one.
2. `correlation` must be finite and in (−1, 1); for a balance of m members it must also be
   above −1/(m − 1) (a covariance matrix with equal correlations is positive definite only
   then). Anything else is `InvalidParams` naming the group; −1/(m − 1) itself is refused.
3. Every episode with a bin of positive σ_r carries the reconciliation in its evidence:
   the corrections close the balance (Σ s_i x*_i = 0 per bin, hence Σ s_i δ̄_i = −r̄), the
   members' standardised corrections are reported and ranked, and the reduced uncertainty of a
   member never exceeds its σ_i.
4. A member whose mean standardised correction is above 1.96 is listed in
   `reconciliation_suspects`: the reconciliation would move its reading by more than 1.96
   times the meter's own standard uncertainty. The factor is deliberately not the correction's
   own standard deviation `|w_i| / σ_r`: with a single balance constraint `δ_i / σ_δ` equals
   `|r| / σ_r` for every member and could not rank them. Equal relative uncertainties give
   the largest meter the largest standardised correction; a meter with a larger declared
   uncertainty ranks above a more precise one of the same size.
5. Nothing else changes: the flagging rule (excess outside the band > k × σ_r), the loss
   band, episodes, the named suspect from change over time, the metrics and the summary are as
   in spec 011 with `correlation` = 0.

## Acceptance criteria

- [x] Pipeline inlet/outlet fixture (inlet 100, outlet 90, 1 % meters): one finding; the
      evidence's reconciled values are both 94.475 and close the balance; `suspect_ranking`
      lists the inlet first (standardised correction 5.525 against the outlet's 4.972), both
      in `reconciliation_suspects`, reduced uncertainty 0.669 for both (`chi2_mean` 55.249).
- [x] `correlation` changes the propagated uncertainty: a violation flagged at ρ = 0 is silent
      at ρ = −0.5 (σ_r larger); a positive correlation tightens σ_r.
- [x] A less precise member (`uncertainty` map) of the same size ranks above a precise one and
      is listed first in `reconciliation_suspects` (2 % meter at z = 11.594, inlet at 2.899,
      the other outlet at 1.449 and not listed).
- [x] A balance whose members all have zero uncertainty and zero resolution has null
      reconciliation keys (no division by σ_r = 0).
- [x] `correlation` of −1, 1 or 2, and −1/(m − 1) for three members are `InvalidParams` naming
      the group; `-0.4` for three members is accepted.
- [x] The existing tests of spec 011 stay green unchanged.
- [x] `docs/checks/catalogue.md` section 24 describes `correlation`, the reconciliation and the
      ranking; the catalogue row 24 is unchanged.

## Test cases

Unit (`checks::balance_residual::tests`): `reconciliation_closes_the_balance_and_ranks_members`,
`correlation_changes_the_propagated_uncertainty`,
`ranking_puts_the_less_precise_member_first`,
`no_reconciliation_without_uncertainty`, `bad_correlation_is_invalid`.

## Out of scope

- The `reconcile.balance` repair operation that applies the reconciled values as a corrected
  layer (spec 080, story S17-2 part B): it needs a multi-series correction through the repair
  module, the Python bindings and the corrections API.
- Per-pair correlation maps (one coefficient for every pair is enough to model a common
  systematic influence), covariances that vary with time, and the F-test of VDI 2048.
- Displaying the reconciliation in the compare view or the console.
