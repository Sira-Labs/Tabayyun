# Spec 075 — Historian compression in the metadata, and three checks that know it

Sprint 16, story S16-2. Depends on: research 05 §2 (exception and compression in PI), the PI
Web API connector (which already keeps a point's compression attributes under
`series.metadata.pi_web_api`), specs 010/011 (`tby.flatline`, `tby.resolution_loss`,
`tby.interpolation_artifacts`), spec 073 (the order of masking and rules in `tby.flatline`),
ADR-0031 (this spec's decision record). Packages: `core/tabayyun-core` (`frame`, the three
checks, `synth`), `core/tabayyun-py`, `api/` (`services/series.py`), `docs/`.

## Goal

A series can say how its historian compressed it: the dead band of the interface, the
swinging-door deviation of the archive and the longest time without an archived point. The
core takes that as part of the series' metadata, the API fills it from what the PI connector
stored or from what a user set, and three checks stop reporting the historian's texture as
the sensor's fault: on a compressed series each of them gives at most one finding of low
severity per run that says what the compression explains, and keeps reporting what it does
not explain.

## User story

As a production engineer, I connect a PI tag with default compression and the run does not
tell me forty times that the pressure "was interpolated" and "is stuck": it tells me once
that the tag is compressed with CompDev 0.2 and that 48 % of it are the lines the archive
draws, and it still tells me when the gauge really froze for longer than CompMax.

## Interface

Core, `SeriesMeta`:

```rust
pub struct Compression {
    pub exc_dev: Option<f64>,      // interface dead band, in the series' unit, >= 0
    pub comp_dev: Option<f64>,     // swinging-door deviation, in the series' unit, >= 0
    pub comp_max_ns: Option<i64>,  // a point is archived at least this often, > 0
}
pub struct SeriesMeta { …, pub compression: Option<Compression> }   // serde default: None
impl SeriesMeta { pub fn compression(&self) -> Option<&Compression> }  // only when it compresses
```

A `Compression` "compresses" when `comp_dev` or `exc_dev` is a number above 0. In JSON:
`"compression": {"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_ns": 28800000000000}`.

API: the series' `metadata` object may hold

```json
{"compression": {"exc_dev": 0.1, "comp_dev": 0.2, "comp_max_s": 28800}}
```

set by a user through the existing metadata routes for a series of any source. Without that
key, `meta_for_core` derives the same from `metadata.pi_web_api` (behaviour 2). Nothing new
is stored; no migration.

Findings: `evidence.compression` (the settings used) and `evidence.explained_by_compression:
true` on a finding the compression explains; metrics `compressed_runs` (flatline),
`compression_linear_share` (interpolation_artifacts).

`synth`: `inject::compress(frame, comp_dev, comp_max_ns)` (swinging door: keeps the points an
archive would keep) and `inject::interpolate(frame, step_ns)` (the regular grid a client
retrieves, linear between the kept points), for the tests.

## Behaviour

**Metadata**

1. `SeriesMeta::validate` refuses a `compression` with a value that is not finite, a
   negative deviation or a `comp_max_ns` that is not above 0.
2. `compression_of(metadata)` in the API, in this order:
   - `metadata.compression` when it is an object: `exc_dev`, `comp_dev` as numbers,
     `comp_max_s` in seconds. A key that is no number is ignored.
   - else `metadata.pi_web_api`: `compdev` and `excdev` (engineering units) as PI gives
     them; `compmax` in seconds; `compressing` 0 or false means the archive does not
     compress, so `comp_dev` and `comp_max_ns` are not set and only `exc_dev` remains.
     `compdevpercent` and `excdevpercent` are not used: PI keeps the engineering-unit
     attribute in step with the percentage, and the span the percentage refers to is not
     among the stored attributes.
   - Values that would fail behaviour 1 are dropped one by one, with a log line
     `series.compression_ignored`; a run never fails on this metadata.
3. The run's parameter record (what a finding's "computed with" shows) carries the
   compression as part of the series metadata it already records.

**`tby.flatline`** (after masking and the floor rule, before findings are made)

4. On a series that compresses and has `comp_max_ns`: a flat run of the `stuck` rule whose
   duration is at most `comp_max_ns` plus one sampling interval is what a signal quieter
   than the dead band looks like, and gives no `stuck` finding. A run longer than that is
   reported as before, with `evidence.compression` and "longer than CompMax" in the summary:
   the archive must have stored a point inside it, and it had the same value.
5. The runs behaviour 4 held back are counted in `compressed_runs`. When there is at least
   one, the check gives one finding of severity `low`, rule `compressed`, over the window
   from the first to the last of them: how many, the longest, the settings, and that a flat
   run within CompMax on a compressed series is no evidence of a stuck sensor.
6. The frozen rule (`frozen_fraction`) is unchanged. A series that compresses without
   `comp_max_ns` is treated as before (there is nothing to compare a run with).

**`tby.interpolation_artifacts`**

7. On a series with `comp_dev` above 0, linear runs are what retrieval between archived
   points draws. The check gives at most one finding, of severity `low`, with
   `explained_by_compression`: the share of samples on linear runs, their number, the
   longest, the settings. It gives it when the check would have given any finding without
   the compression. No per-run findings.
8. `compression_linear_share` is the share; the existing metrics stay.

**`tby.resolution_loss`**

9. On a series that compresses, a segment's finding whose observed smallest step is at most
   `COMPRESSION_STEP_FACTOR` (2) times the larger of `comp_dev` and `exc_dev` is what the
   dead band does to a quiet signal: such segments give no finding of their own. When there
   is at least one, the check gives one finding of severity `low` over them, with
   `explained_by_compression`, the number of segments, the largest step and the settings
   ("the step is CompDev's, not the instrument's").
10. A segment whose step is coarser than that is reported as before.

**All three**

11. Without `compression`, or with one that does not compress, every output is byte for byte
    what it is today (a test compares).
12. The catalogue's entries for checks 9 (flatline), 16 and 17 describe the rule and drop
    "planned for R2".

## Decisions (ADR-0031)

- **The compression is metadata of the series, not a parameter of a check**: three checks
  read it, the connector knows it, and a suite should not have to repeat a tag's settings.
- **Low severity, one finding per check and run**, instead of silence: the user should see
  that the series is compressed and how much of it is the archive's drawing; `Severity` has
  no level below `low`, and adding one would touch scoring (out of scope).
- **Engineering units only.** Percent attributes need the span.
- **A flat run longer than CompMax is still `stuck`.** The archive stored a point in it; the
  value did not move by more than the dead band for that long, which is what the rule is
  for. A quiet healthy signal with wide dead bands will still be reported there, and the
  finding says which settings made it so.
- **Recorded versus interpolated retrieval is not told apart.** The rules hold for both: on
  recorded data the archived points are sparse and the runs of the checks short or absent;
  on interpolated data the lines and the repeats are there.

## Acceptance criteria

- [ ] A synthetic pressure signal (1 s truth, noise below the dead band for long stretches,
      a slow drift, one real freeze longer than CompMax), compressed with
      `inject::compress` and retrieved with `inject::interpolate` at 1 minute, gives with
      the compression in its metadata: one `low` finding from each of the three checks at
      most, and one `stuck` finding for the freeze; without the metadata it gives more than
      five findings from `tby.interpolation_artifacts` or `tby.flatline` (the test asserts
      both counts).
- [ ] Behaviour 11: the outputs of the three checks on the existing synthetic faults are
      unchanged without compression.
- [ ] `validate` refuses each case of behaviour 1; the binding passes `compression` through
      `meta_json`.
- [ ] `compression_of`: the user's key wins; PI's attributes map as behaviour 2 says;
      `compressing` 0 drops `comp_dev`; bad values are dropped with the log line; a database
      test runs a series with PI metadata through a run and finds the `compressed` finding.
- [ ] Every new finding has evidence JSON and a plain-language summary; the catalogue is
      updated; ADR-0031 exists.
- [ ] `make lint` and `make test` pass.

## Test cases

Unit (`tabayyun-core`): `compress_keeps_the_points_a_swinging_door_keeps` (every dropped
point is within `comp_dev` of the line between its kept neighbours; a point at least every
`comp_max_ns`); the acceptance scenario; per check: explained, not explained, mixed;
`a_run_longer_than_comp_max_is_still_stuck`; `without_comp_max_flatline_is_unchanged`;
`exc_dev_alone_explains_a_resolution_step`; metadata validation; the unchanged-output test.

Binding: a run with compression in `meta_json`.

API: `compression_of` cases (unit); the database test of the acceptance list.

## Out of scope

- A level below `low` and its place in the score; hiding low findings in the web.
- Percent attributes and the span; `ExcMax`, `CompMin`.
- OPC UA dead bands (monitored-item filters) as a source of the same metadata; S16-4.
- A form field for the compression in the web's series metadata editor (the key can be set
  through the metadata route).
- Episodes of linear runs on series without compression: spec 074 (S16-3).
