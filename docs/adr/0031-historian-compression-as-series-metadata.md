# ADR-0031: A historian's compression is metadata of the series; three checks say once what it explains

- **Status:** Accepted
- **Date:** 2026-12-21
- **Deciders:** maintainers (standing decision on technical design)

## Context

Research 05 §2 describes what a PI archive does to a tag: the interface drops a value within
`ExcDev` of the last one it sent, the archive keeps only the points needed to rebuild the
signal within `CompDev` by linear interpolation (swinging door), and a point is archived at
least every `CompMax` (8 h by default). A client that retrieves such a tag gets straight lines
between the archived points, flat stretches where the signal was quieter than the dead band,
and a value grid no finer than the dead band. `tby.interpolation_artifacts`, `tby.flatline`
and `tby.resolution_loss` report exactly these three textures as faults of the sensor, run by
run. The PI Web API connector already stores a point's compression attributes under
`series.metadata.pi_web_api`, but the core never saw them: the catalogue carried the rule as
"planned for R2 (needs connector metadata the check does not receive yet)". Checks are pure
(`run(frame, ctx)`), a finding's shape must stay stable (ADR-0013), and `Severity` has four
levels, the lowest being `low`.

## Decision

- **The compression is metadata of the series, not a parameter of a check.** `SeriesMeta` has
  an optional `compression` (`exc_dev`, `comp_dev` in the series' unit, `comp_max_ns`),
  validated wherever a frame is built (finite, deviations of 0 or above, `comp_max_ns` above
  0). It "compresses" when a deviation is above 0. The API fills it in `meta_for_core` from
  the series' `metadata.compression` (set by a user: `exc_dev`, `comp_dev`, `comp_max_s`)
  or, without that key, from `metadata.pi_web_api` (`excdev`, `compdev`, `compmax`;
  `compressing` 0 leaves only the interface's dead band). Nothing new is stored. A stored
  value the core would refuse is dropped and logged (`series.compression_ignored`); a run
  never fails on this metadata.
- **Low severity, one finding per check and run, instead of silence.** On a compressed
  series each of the three checks gives at most one finding of severity `low` with
  `evidence.explained_by_compression` and the settings used (`evidence.compression`): the
  flat runs within CompMax, the share of samples on linear runs, the segments whose step is
  the dead band's. What the compression does not explain is reported as before.
- **Engineering units only.** `compdevpercent` and `excdevpercent` are not used: PI keeps the
  engineering-unit attribute in step with the percentage, and the percentage needs the span.
- **A flat run longer than CompMax is still `stuck`.** The archive stored a point inside it
  and the value was the same; the finding says "longer than CompMax" and carries the
  settings. Without `comp_max_ns` the flatline check has nothing to compare a run with and
  is unchanged.
- **Recorded and interpolated retrieval are not told apart.** The rules hold for both: on
  recorded data the archived points are sparse and the runs short or absent; on interpolated
  data the lines and the repeats are there.
- **Without `compression`, or with one that does not compress, every output of the three
  checks is what it was** (a test compares them with a recorded output).

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| Compression as parameters of each check (suite rules) | no change to `SeriesMeta` | a suite would repeat a tag's settings three times; the connector's knowledge would not reach a run by itself | three checks read it and the connector knows it |
| Silence: no finding on a compressed series | least noise | the user never learns that half the series is the archive's drawing, or that the check was softened | the series' texture is worth one line |
| A severity below `low` (`info`) | says "not a fault" exactly | touches scoring, the API's enums, filters and the web | out of scope; `low` weighs 0.1 |
| Use the percent attributes with the span | covers points configured in percent only | the span is not among the stored attributes; PI keeps both forms in step | engineering units are always there |
| Tell recorded from interpolated retrieval (irregular timestamps) and apply the rules only to the latter | sharper rule | a heuristic on timestamps that fails for regular scan classes; the rules are harmless on recorded data | no evidence it is needed |
| A flat run on a compressed series is never stuck | no false positive on a quiet signal with wide dead bands | a frozen gauge on a compressed tag would never be found | CompMax is the one thing the archive promises |

## Consequences

- `SeriesMeta` and the binding's `meta_json` accept `compression`; `SeriesMetaIn` in the API
  mirrors it (`CompressionIn`). No migration; the catalogue stays at 41 ids.
- A PI series whose metadata was imported is treated as compressed from its next run on,
  without anyone setting anything: its flatline, interpolation and resolution findings
  change (fewer, and one of low severity each). A user switches this off with
  `"compression": {}` in the series' metadata.
- A quiet healthy signal with wide dead bands is still reported as stuck once a flat run
  outlasts CompMax; the finding names the settings that made it so.
- The flat run a client sees within CompMax exists only where the archived points around it
  have the same value (a reading that did not change at the transmitter's resolution);
  between two archived points with different values retrieval draws a shallow line, which
  is `tby.interpolation_artifacts`' part of the rule.
- `synth` gains `inject::compress` (swinging door) and `inject::interpolate` (the retrieved
  grid) for tests.
- Not built: a level below `low`, the percent attributes, `ExcMax` and `CompMin`, OPC UA dead
  bands as a source of the same metadata, a form field in the web's metadata editor.
