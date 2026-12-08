# ADR-0023: Plant capacity in series metadata; turbine groups

- **Status:** Accepted
- **Date:** 2026-12-07
- **Deciders:** maintainers (standing decision on technical design)

## Context

Check 29 (`energy.pv.clipping`) needs the AC capacity of the plant a power series belongs
to; check 30 (`energy.wind.power_curve_outlier`) needs a turbine's power together with the
wind speed at it, and its rated power. The catalogue also lists, for check 30, "implausible
statistics (10-minute minimum above the mean, standard deviation below 0)" and "without a
matching status code" for stoppages. Spec 044 builds both (S12-5) on what exists: location
and irradiance component are keys of a series' `metadata` (ADR-0022), several series reach a
check as a series group (ADR-0021), and there are no status-code series and no model of a
signal's statistics channels (minimum, maximum, standard deviation of an interval).

## Decision

- **`ac_capacity` is a key of a series' `metadata`**, in the unit of the series, passed to
  the core as `SeriesMeta.ac_capacity`, as location is. Check 29 runs only on series that
  have it: it is what says "this power series is a PV plant's".
- **A turbine is a series group of a new kind, `turbine`**, with roles `power` and
  `wind_speed` (exactly one each). `rated_power`, `cut_in` and `cut_out` are group params.
- **"Flagged" means the sample's quality**, since there are no status codes: a clipped or
  stopped sample whose quality is `good` is unflagged; one marked `uncertain` or `estimated`
  by its source counts as accompanied by a flag.
- **The statistics rule of check 30 is not built.** It needs the minimum and standard
  deviation channels of a signal as series with a known relation to the mean; that belongs
  to the asset model.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| `physical_max` as the capacity | already a column | every series with a physical limit would be judged for clipping | it means something else |
| Capacity estimated from the data | no metadata | a plant that never reaches its limit gets a wrong one, and loads are judged too | the gate is the point |
| Wind speed as a parameter naming a series | no group | checks get frames, not ids | groups exist for this |
| Roles for minimum and standard deviation in the group | the statistics rule could be built | four more optional roles for one rule, before assets say how channels relate | later, with assets |

## Consequences

- `series_groups.kind` and `series_group_members.role` take new values (migration 0027).
- The catalogue API lists 32 ids after this spec; all 30 numbered checks are built, check 30
  without its statistics rule.
- When status series exist, "flagged" can read them; the quality rule stays as the fallback.
