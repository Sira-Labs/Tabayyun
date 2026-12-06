# ADR-0022: Site location in series metadata; irradiance groups

- **Status:** Accepted
- **Date:** 2026-12-06
- **Deciders:** maintainers (standing decision on technical design)

## Context

Checks 27 (`energy.pv.irradiance_limits`) and 28 (`energy.pv.time_shift`) need the position
of the sun, so the latitude and longitude of the site a series is measured at. Check 27 also
compares global, direct and diffuse irradiance where a site measures more than one. Spec 043
builds both (S12-4) on what exists:

- The core's `SeriesMeta` has no location. The API's series have typed columns for what the
  checks read (unit, kind, limits) and a free `metadata` object (JSON, at most 8 KiB) that is
  not passed to the core.
- There is no asset model yet (`asset_path` is a text); the catalogue's "needs asset
  metadata (lat/lon, capacity, registers)" assumed one.
- A check has one scope (ADR-0021): a rule that reads several series is a cross check on a
  series group.

## Decision

- **`SeriesMeta` gains `latitude` and `longitude`** (degrees, north and east positive, both
  or neither). A check that needs them and does not find them is skipped as missing metadata.
- **The API reads them from the series' `metadata` object** (keys `latitude`, `longitude`),
  validates them when the metadata is written, and passes them to the core. No column and no
  migration for them: when assets become rows, location moves there and the keys stay as an
  override.
- **Which component an irradiance series is** (`ghi`, `dni`, `dhi`, `poa`) is the metadata
  key `irradiance_component`, passed the same way; plane-of-array series are not judged by
  the horizontal limits.
- **The irradiance components of a site are a series group of a new kind, `irradiance`**,
  with roles `ghi` (exactly one), `dni` and `dhi` (at most one each), at least two members.
- **Check 27 is two ids**, as check 26 is: `energy.pv.irradiance_limits` on one series (the
  limits of its component and night-time values) and `energy.pv.irradiance_consistency` on
  irradiance groups (component sum and diffuse ratio); catalogue rows 27 and 27b.
- **Solar position is computed in the core** (pure Rust, no dependency), to the accuracy the
  limits need (about 0.01° over 1950–2050), not to that of an almanac.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Columns `latitude`, `longitude` on `series` | typed, indexed | a migration, forms and API fields for two numbers that belong to an asset | assets are not built yet |
| Location as check parameters | no metadata | a suite is shared by series of many sites | wrong place |
| Location as group params | groups exist | a single power series would need a group to be checked for a time shift | most PV series stand alone |
| A solar-position crate | less code | a dependency for some forty lines of arithmetic; licences to check | not worth it |

## Consequences

- Series without the two keys are skipped by checks 27 and 28 with the reason; the default
  suite can list the checks without flooding other series.
- `series_groups.kind` and `series_group_members.role` take new values (migration 0026).
- The catalogue API lists 30 ids after this spec (27 numbered so far, plus 26b and 27b).
