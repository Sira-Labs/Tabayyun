# Spec 090 — Operating-mode segmentation

Sprint 20, story S20-2. Depends on: 028 (baseline profiles), 054 (masking outside physical
limits), 073 (shut-in masking, the precedent for a mask a check honours), 089 (asset types).
Packages: `core/tabayyun-core`, `core/tabayyun-py`, `api`, `web`, `docs`.

## Goal

A series can say when its asset is **idle** (by a threshold on its own value) and when it
is in **maintenance** (by listed time windows). Everything else is **running**. The core
segments every frame into these modes, computes a profile per mode, and the checks that
judge values against what is usual for the series look at the running samples only, against
the running profile. A pump that stands still for a night no longer raises an
operational-range, flatline, change-point or drift finding, and its idle hours no longer
widen the band its running hours are judged against. Every finding says in which mode it
lies, and the series page shows the modes' windows and shares.

## User story

As a process engineer I say once that my pump is idle below 0.5 bar and was in maintenance
last week, so that the findings I triage are about the pump while it runs and not about
every stop and start.

## Interface

### Where the modes are defined

In the series' `metadata` object, under the key `operating_modes` (like the site's location,
ADR-0022, and the compression, ADR-0031; no migration):

```json
{
  "operating_modes": {
    "idle": {"below": 0.5, "min_duration": "10m"},
    "maintenance": [
      {"from": "2026-12-01T06:00:00Z", "to": "2026-12-03T18:00:00Z", "note": "seal change"}
    ]
  }
}
```

- `idle` (optional): exactly one of `below` and `above` (a finite number), and
  `min_duration` (a duration as elsewhere in the catalogue, `"30s"` to `"30d"`, default
  `"10m"`). A sample is idle when its value is finite, of usable quality, and at or below
  `below` (at or above `above`), inside a stretch of such samples that lasts at least
  `min_duration` from its first to its last sample. A shorter stretch is a dip and stays
  running. A NaN or unusable sample inside a stretch neither ends nor extends it; a gap
  longer than three expected intervals ends it.
- `maintenance` (optional): at most 200 windows `{from, to, note?}`; `from` and `to` are
  RFC 3339 instants with an offset, `from < to`; `note` at most 200 characters. Overlapping
  windows are merged. Maintenance wins over idle.
- An empty or absent object means no modes: the series behaves exactly as before this spec.

*Edited during implementation:* the `metadata` object holds at most 8 KiB (spec 004), and
that limit is reached first: about 120 windows without notes fit. A request with more is
refused as `metadata` that is too large, before the limit of 200 windows is looked at. The
limit of 200 stays (it is what the core refuses), and ADR-0037 records the consequence.

`PATCH /api/series/{id}` validates the key with the rest of `metadata` and answers 422 with
`{"field": "metadata.operating_modes…", "message": …}` in the shape the route already uses
for metadata errors. Unknown keys inside `operating_modes` are refused.

### Core

- `SeriesMeta.operating_modes: Option<ModeSpec>` (serde, default none), carried by
  `SeriesMetaIn` of the bindings. *Edited during implementation:* the core's form is in
  nanoseconds, like `compression.comp_max_ns`: `{"idle": {"below" | "above",
  "min_duration_ns"}, "maintenance": [{"from_ns", "to_ns"}]}`. The api turns the stored
  definition into it (`operating_modes_of`); a window's `note` stays in the api.
- `modes::Modes`: the sorted, disjoint windows `[start, end)` of `idle` and `maintenance`
  of one frame; `Modes::segment(frame)` builds them from the frame and its meta;
  `mode_at(ts)`; the share of the frame's samples in each mode.
- `Profile.by_mode: BTreeMap<String, Profile>` (serde default empty): with modes,
  `Profile::compute` fills `running` and `idle` with the profile of the samples of that
  mode (each without a `by_mode` of its own). The top-level statistics stay those of the
  whole frame, so a stored baseline reads as before. Maintenance samples are in neither.
  *Edited during implementation:* a mode's profile is that of the frame with every other
  sample as NaN, which is what a mode-aware check computes itself for behaviour 4; so its
  value statistics are the mode's, and `n_samples`, the timing and the quality shares stay
  the whole frame's. The profile also records the definition it was computed with
  (`Profile.modes`, none without modes): see behaviour 4.
- `Registry::run` segments once per series. The **mode-aware checks** get the frame with
  every sample that is not running set to NaN (the idiom of spec 054) and the running
  profile as their baseline: `tby.flatline`, `tby.operational_range`, `tby.spikes`,
  `tby.rate_of_change`, `tby.resolution_loss`, `tby.interpolation_artifacts`,
  `tby.scale_shift`, `tby.noise_level`, `tby.level_drift`, `tby.distribution_drift`,
  `tby.changepoint`, `tby.seasonality_break`. Every other check sees the frame as it is:
  timing and completeness do not depend on the mode, and physical limits, the sign and the
  quality flags hold in every mode. The domain packs (`energy.*`) are not mode-aware.
- When the context's baseline has no `running` profile (it was stored before the modes
  were defined), the mode-aware checks compute it from the masked frame (`"baseline":
  "self"` in the evidence), not from the mixed baseline.
- With modes, every finding of the series carries `evidence.mode`: the mode at the start
  of its window (*edited during implementation:* also the findings of checks across series
  that are filed under the series, and those of plugin checks added to the run). Two metrics per series and run: `idle_fraction` and `maintenance_fraction`
  (share of the frame's samples), under the id `tby.operating_modes`.
- The catalogue entry of each mode-aware check says so (`mode_aware: true`), so that the
  web can name them.

### API

- `GET /api/series/{id}/modes?from=&to=` (`read`): the modes of the window, computed
  by the core over the cached raw layer like the chart:
  `{"defined": bool, "window": {"from", "to"} | null, "shares": {"running", "idle",
  "maintenance"}, "windows": [{"mode", "from", "to"}], "truncated": bool}`; at most 500
  windows, the newest first. The window parameters and their errors are those of the chart
  route. `defined: false` with empty lists when the series has no modes.

  *Edited during implementation:* the parameters are `from` and `to`, not `from_ns` and
  `to_ns`: the spec asked for the chart route's window parameters, and those are their
  names (RFC 3339 or epoch ns, both or neither, default the chart's default window). The
  answer names the `window` it is for, because the default is the server's choice; instants
  are ns as strings, as in the chart's answer. Idle is decided on the samples of the window
  that is asked for (behaviour 1), so a stop cut by the window's edge may be shorter than
  the minimum duration there. Windows are cut to the window; a window the cache holds
  nothing of still lists the maintenance in it.
- `GET /api/series/{id}/baseline` (as it is) returns the profile with `by_mode`.
- A change of `metadata.operating_modes` makes the series' stored baseline due for
  recomputation in the way a change of the series' other metadata does (spec 028); until
  then behaviour 4 applies.

  *Edited during implementation:* spec 028 has no such way: no change of a series' metadata
  makes its baseline due, the scheduler alone decides by `series.baseline_checked_at` (once
  a day). So this spec adds the smallest one: a `PATCH` that changes the definition (in the
  core's form: another threshold, duration or window; not another note) clears
  `baseline_checked_at`, and the scheduler's next hourly tick claims the series first. The
  baseline job profiles with the series' definition and stores nothing when the definition
  changed while it computed. "Until then" is made exact by `Profile.modes`: see behaviour 4.
- Open to API tokens like the chart route (viewer).

### Web

- Series page, metadata panel: "Operating modes" (editor): idle below or above a value and
  the minimum duration; the maintenance windows as a list with add and remove. Viewers see
  the definition.
- Series page: for the chart's window, the shares of the three modes and the list of idle
  and maintenance windows.
- Baseline panel: the running and the idle profile's band (p0.1, median, p99.9) beside the
  whole one when the baseline has them.
- A finding shows its mode when its evidence has one.
- The check catalogue marks the mode-aware checks.

## Behaviour

1. Segmentation is pure and in the core. Idle is decided on the frame the run reads: a
   stretch that began before the window counts from the window's first sample.
2. A mode-aware check never reports a sample that is idle or in maintenance, and such a
   sample breaks a run of consecutive samples.
3. `affected_fraction` and shares stay relative to the whole window, as before.
4. A baseline without `running` → the running profile of the frame itself.
   *Edited during implementation:* the same holds for a baseline whose `running` profile
   was computed with another definition than the series has now (`Profile.modes` differs):
   a stale running profile would judge the new running samples against the old ones.
5. A series whose every sample is idle or in maintenance raises no finding of a
   mode-aware check.
6. Re-scoring and the single-series run read the modes from the series as it is now, like
   its unit and limits.
7. Corrections previews and repairs are not changed by this spec.
8. Without `operating_modes` nothing changes: the same findings, metrics and evidence as
   before (no `mode` key, no `tby.operating_modes` metrics, `by_mode` empty).

## Acceptance criteria

- [x] A synthetic pump series with nightly stops raises operational-range, flatline and
      change-point findings without modes and none of them with `idle` defined, while an
      excursion injected into a running stretch is still found.
- [x] Idle hours do not widen the operational band: the band in the evidence is the
      running profile's.
- [x] A dip shorter than `min_duration` stays running and is judged.
- [x] A maintenance window removes the findings of the mode-aware checks inside it; a
      physical-range violation inside it is still found.
- [x] `Profile::compute` fills `by_mode.running` and `by_mode.idle`; a profile stored
      before this spec deserialises.
- [x] Every finding of a series with modes carries `evidence.mode`; a series without
      modes is byte-for-byte as before (a test compares the outputs).
- [x] `PATCH /api/series/{id}` validates `metadata.operating_modes` and answers every
      error named above with 422.
- [x] `GET /api/series/{id}/modes` returns shares and windows; viewer tokens may read it.
- [x] A dataset run and a re-scoring of it honour the modes.
- [x] The web edits the modes, lists the windows and shows a finding's mode.
- [x] `make lint` and `make test` pass.

## Test cases

Unit (`core`): `modes` (below, above, min duration, dip, gap, unusable samples,
maintenance wins, merge of windows, shares); `profile` (by mode, old JSON); one
synthetic-fault test per mode-aware check (an idle stretch that raises a finding without
modes raises none with, and a fault in a running stretch is still found); `registry`
(evidence mode, metrics, unchanged output without modes).
Bindings (`tabayyun-py`): the meta carries the modes; the profile's `by_mode` round-trips.
Unit (`api`): validation of `operating_modes`.
Integration (`api/tests/db`): PATCH validation; the modes route; a dataset run with and
without modes; re-scoring; route permissions and token classification.
Web (`vitest`): the editor, the windows list, the finding's mode.

## Out of scope

- Modes from another series (a run-status tag of the asset) — follow-up in `TASKS.md`.
- Default modes on an asset type (spec 089) for a whole fleet — follow-up.
- Checks on the idle samples themselves (zero drift while idle) — follow-up.
- Shading the modes in the series chart — follow-up.
- Mode-aware domain packs (`energy.*`) and cross-series checks.
- Learning the modes from the data (clustering).
