# ADR-0021: Metering groups, and check 26 in two parts

- **Status:** Accepted
- **Date:** 2026-12-05
- **Deciders:** maintainers (standing decision on technical design)

## Context

The catalogue lists check 25 (`energy.metering.register_reconciliation`) with "needs: register
series, multiplier, rollover value" and check 26 (`energy.metering.usage_plausibility`) with
three rules, the third of which ("kWh = 0 while kvarh > n") reads a second, optional series.
Spec 042 builds both (S12-3) on what the core has:

- A check is either a `Check` (one series) or a `CrossCheck` (a series group of one kind,
  spec 008). Its id has one scope in the catalogue, and a suite configures it by id.
- Series metadata has no multiplier and no rollover value; a series group has free `params`.
- Group kinds are `related`, `redundant` and `balance`, with roles fixed per kind.

## Decision

- **A meter is a series group of a new kind, `metering`.** Roles: `interval` (exactly one),
  `register` (at most one), `reactive` (at most one); at least two members. The meter's
  `multiplier` and the register's `rollover` are group params.
- **Check 25 is a cross check on metering groups** that have a register. The finding goes to
  the interval series: it is what a repair apportions.
- **Check 26 is two checks with two ids.** `energy.metering.usage_plausibility` is a
  single-series check with the rules that need no second series (zero intervals per day,
  usage against history). The reactive rule is the cross check
  `energy.metering.reactive_without_active` on metering groups with a reactive member. The
  catalogue keeps one number, 26, with two rows (26 and 26b).
- **Thresholds of UBP, AEMO and Elexon/MHHS are parameter values**, documented in the
  catalogue and tested by name. Selectable presets stay with S14-1.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Register as a parameter of the interval series (`register_series: id`) | no group | checks are pure and get frames, not ids; a second way to pass series | groups exist for this |
| Reuse `balance` with input and output | no new kind | a register is not a flow; balance checks would run on it | wrong meaning |
| One id for check 26 with a series part and a group part | catalogue unchanged | one id with two scopes: suites, rescoring and the catalogue API assume one | not worth the special case |
| Check 26 only on groups | one check | a meter without register or reactive series could not be checked | most have neither |
| Multiplier and rollover as series metadata | one place per series | a migration and a core field for one check; a multiplier belongs to the meter, not to one channel | group params suffice |

## Consequences

- The catalogue API lists 26 ids for 30 numbered checks so far (24 + 25, 26, 26b... as they
  come); tests that count ids count 27 after this spec.
- `series_groups.kind` and `series_group_members.role` take new values (migration 0025).
- S14-1's presets set parameters of these checks; S14-2's `replace.with_register_
  apportionment` reads the evidence of check 25.
