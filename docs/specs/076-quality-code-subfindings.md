# Spec 076 — Quality-code sub-findings: the OPC UA status code behind `uncertain`

Sprint 16, story S16-4. Depends on: spec 023 (OPC UA connector and its quality table), research 05
§2 ("OPC UA / OPC DA quality"), spec 006 (the Parquet cache), catalogue #6 (`tby.quality_flags`).
Packages: `core/tabayyun-core` (`quality.rs`, `frame.rs`, `cache.rs`, `checks/quality_flags.rs`),
`core/tabayyun-py`, `api` (`connectors/opc_ua/connector.py`, `services/fetches.py`), `docs/`.

## Goal

`Good_LocalOverride`, `Good_Clamped` and the `Uncertain_*` status codes already arrive as
`uncertain` (spec 023), but the report cannot say *why* a value is uncertain. A hand-set value
and a value clamped at a limit look like any other uncertain sample, so the operator never sees
that the source itself flagged the measurement. This spec keeps the raw OPC UA status code
beside the four-state quality, from the connector through the cache into the check, and gives
`tby.quality_flags` **sub-findings**: one finding per run of samples whose status code is
`Good_LocalOverride` ("manual override"), `Good_Clamped` ("clamped at limit") or an
`Uncertain_*` code ("uncertain status"), with the raw code in the evidence, regardless of the
share thresholds.

## User story

As a production engineer I see in the run report that 40 samples of the flow tag were set by
hand (manual override) and that the pressure was clamped at a limit, so that I do not trust a
good-looking reading that is not a measurement.

## Interface

### The raw status code beside the quality

- **Connector batch.** A connector's table may carry one extra column `quality_code`
  (`uint32`): the source's own status code for each sample. `quality_code` is **optional**;
  `BATCH_SCHEMA` stays `(ts, value, quality)`. The `opc_ua` connector writes it with the raw
  OPC UA `StatusCode` (u32, info bits included) of every row; every other connector omits it.
- **Fetch engine.** `_checked` keeps `quality_code` when the connector's table has it (cast to
  `uint32`) and still drops other columns; a table without it is checked as before.
- **Core frame.** `SeriesFrame` gains `quality_code: Option<Vec<u32>>` (same length as `ts`
  when present). 0 is "no code" for a row. `SeriesFrame::from_record_batch_ext` reads a column
  named `quality_code` when the batch has one (any integer type, null as 0; a value outside the
  `u32` range is refused as a malformed `quality_code`); a batch without
  the column, or with only nulls or zeros, gives `None`. No Python binding signature changes: the
  column is found by name. `to_record_batch` appends `quality_code: uint32` when the frame has
  codes. `normalized` keeps the codes of the rows it keeps (an exact duplicate needs the same
  code too).
- **Cache (spec 006).** The Parquet objects gain a nullable `quality_code` (`uint32`) column at
  the end of the schema. New objects always write it (null for a row without a code); an
  object written before this spec has no such column and reads as 0. A series whose rows all
  read as 0 (no codes at all) has `quality_code: None`, so a frame round-trips through the
  cache unchanged.

### The status flag table (`core`, `quality.rs`)

`opc_status_flag(code: u32) -> Option<StatusFlag>` with `StatusFlag { kind: &'static str,
label: &'static str }`. The code is masked to its 16 high bits (`code & 0xFFFF_0000`; info bits
such as `LimitHigh` do not change the flag), first match wins:

| Status (high 16 bits) | `kind` | `label` |
|---|---|---|
| `0x0096_0000` `Good_LocalOverride` | `manual_override` | `manual override` |
| `0x0030_0000` `Good_Clamped` | `clamped_at_limit` | `clamped at limit` |
| `0x408F_0000` `Uncertain_NoCommunicationLastUsableValue` | `uncertain` | `Uncertain_NoCommunicationLastUsableValue` |
| `0x4090_0000` `Uncertain_LastUsableValue` | `uncertain` | `Uncertain_LastUsableValue` |
| `0x4092_0000` `Uncertain_InitialValue` | `uncertain` | `Uncertain_InitialValue` |
| `0x4093_0000` `Uncertain_SensorNotAccurate` | `uncertain` | `Uncertain_SensorNotAccurate` |
| `0x4094_0000` `Uncertain_EngineeringUnitsExceeded` | `uncertain` | `Uncertain_EngineeringUnitsExceeded` |
| `0x4095_0000` `Uncertain_SubNormal` | `uncertain` | `Uncertain_SubNormal` |
| `0x4096_0000` `Uncertain_AboveNormal` | `uncertain` | `Uncertain_AboveNormal` |
| `0x4097_0000` `Uncertain_BelowNormal` | `uncertain` | `Uncertain_BelowNormal` |
| any other `Uncertain_*` (top two bits `01`), except `0x4091_0000` `Uncertain_SubstituteValue` | `uncertain` | `uncertain status` |

Everything else — Good, Bad, and `Uncertain_SubstituteValue` (which spec 023 maps to
`estimated`) — has no flag. A `Bad` code never yields a sub-finding: it is already a `bad`
share finding.

### `tby.quality_flags` sub-findings

After its share findings, the check takes the normalised frame's `quality_code` when present
and classifies every sample with `opc_status_flag`. A **run** is a maximal contiguous sequence
of samples with the same `kind`. Each run is one finding:

- `check_id` `tby.quality_flags`, dimension `validity`, severity `medium` (fixed), window the
  run's (as the share findings' runs), `affected_fraction` `run_samples / n`.
- `summary`: `<run_samples> samples flagged '<label>' by the source status (0x<code>): <why>`
  with the code of the run's first sample as 8 hex digits and the reason by kind:
  `manual_override` "a hand-set value is not a measurement", `clamped_at_limit` "clamped at a
  limit hides what the sensor read", `uncertain` "the source itself marks the value uncertain".
- `evidence`: `{"sub": kind, "label": label, "status_code": <u32 of the run's first sample>,
  "quality": "uncertain", "run_samples": <n>, "runs": <runs of this kind in the window>,
  "share": <samples of this kind / n>}`.

Sub-findings do **not** depend on `max_bad` / `max_uncertain` / `max_estimated`: one overridden
sample in a day is reported. At most `max_run_findings` (default 100) sub-findings are emitted
in one frame, in time order; the rest is covered by the counts in `runs` and `share`, and a
sub-finding summary keeps the count of its own kind. The check's parameters, metrics and share
findings are unchanged, and a frame without codes (every non-OPC source, every upload, every
old cache object) gives exactly the findings it gave before.

## Behaviour

1. An OPC UA fetch returns a table with `ts`, `value`, `quality` and `quality_code` (the raw
   `StatusCode` of each row); `quality` follows spec 023's table unchanged.
2. The fetch engine accepts the extra column and writes it to the cache; a connector table
   without it is accepted as before, one with a malformed `quality_code` is refused as a
   malformed batch (non-retryable).
3. A cache write followed by a read returns the same `quality_code` per row; a frame without
   codes is written with nulls and read back as `None`; an object written before this spec
   (no `quality_code` column) reads as no codes.
4. `tby.quality_flags` on a frame with codes emits share findings as before and, in addition,
   one sub-finding per run of flagged samples: `Good_LocalOverride` → `manual_override`,
   `Good_Clamped | LimitHigh` → `clamped_at_limit`, `Uncertain_LastUsableValue` → `uncertain`
   with its label; a `Good`, `Bad` or `Uncertain_SubstituteValue` code gives no sub-finding.
5. Two adjacent flagged samples of the same kind are one run; a sample of another kind (or an
   unflagged sample) breaks it. Flags are found on the normalised frame (sorted, deduplicated),
   as the share findings are.
6. A frame with codes but no flag in it (e.g. only `Good` codes) gives the same findings as a
   frame without codes.
7. `max_run_findings` bounds the sub-findings of a frame (100 by default); the evidence of each
   emitted sub-finding still counts every run and sample of its kind in the window.
8. The `bad_share`, `uncertain_share` and `estimated_share` metrics and the three share
   findings are unchanged: an overridden or clamped sample still counts as `uncertain`.

## Acceptance criteria

- [x] `opc_status_flag` maps the table above (info bits masked, `Uncertain_SubstituteValue`
      and Bad/Good plain → `None`).
- [x] `SeriesFrame` reads and writes an optional `quality_code` column by name; a batch without
      it gives `None`; `normalized` keeps the codes with its rows.
- [x] Cache write/read round-trips the codes; frames without codes and old objects without the
      column read as `None`.
- [x] The `opc_ua` connector emits the raw status code per row; `_checked` keeps it.
- [x] `tby.quality_flags` emits a sub-finding per run for `Good_LocalOverride`,
      `Good_Clamped` and `Uncertain_*` with the evidence above, independent of the share
      thresholds, and none for `Good`, `Bad` or `Uncertain_SubstituteValue`.
- [x] A frame without codes gives exactly the findings it gave before.
- [x] The asyncua fixture's overridden node yields a `quality_flags` sub-finding through the
      connector and the core (`manual_override` at minute 100, `clamped_at_limit` at 200,
      `uncertain` `Uncertain_LastUsableValue` at 400; none at 300 and 500).
- [x] Docs: catalogue #6, `TASKS.md`, `docs/roadmap/sprints.md`, `CHANGELOG.md`, spec 023's
      out-of-scope line.

## Test cases

Unit (Rust, `tabayyun-core`):

- `quality::tests::opc_status_flags`: the table with and without info bits; SubstituteValue,
  Good, Bad and unknown Uncertain codes.
- `frame::tests::quality_code_round_trip`: `to_record_batch` → `from_record_batch` keeps the
  codes; a batch without the column gives `None`; `normalized` reorders codes with the rows and
  treats a different code as a conflict, not an exact duplicate.
- `cache::tests::quality_code_round_trip`: write and read a frame with codes; a frame without
  codes reads back `None`; all-null codes read as no codes.
- `cache::tests::legacy_object_without_quality_code_column_decodes_as_no_codes`: a Parquet
  object whose schema has no `quality_code` column (as written before this spec) decodes as no
  codes.
- `checks::quality_flags::tests::sub_findings_for_override_clamped_and_uncertain`: a frame with
  runs of each kind (below the share thresholds) yields one sub-finding per run with its kind,
  label, status code and counts.
- `checks::quality_flags::tests::sub_findings_split_runs_by_kind_and_count_their_kind` and
  `sub_findings_respect_max_run_findings`: adjacent runs of different kinds, runs broken by an
  unflagged sample, and the `max_run_findings` cap.
- `checks::quality_flags::tests::no_codes_and_unflagged_codes_give_no_sub_findings`: frames
  without codes, or with only Good, Bad and SubstituteValue codes, give the same findings.

Unit (Python, `api/tests`):

- `test_opc_ua_status.py`: `quality_code` of `convert`? (no) — `test_opc_ua_connector.py`:
  `test_a_day_with_quality` also asserts the `quality_code` column carries the raw codes
  (`0x00960000` at 100, `0x00300000` at 200, `0x40910000` at 300, `0x40900000` at 400,
  `0x808B0000` at 500, `0` elsewhere).
- `test_opc_ua_connector.py::test_overridden_node_yields_quality_flags_sub_findings`: the
  fixture's fetched table through `tabayyun_core.run_checks_multi` with only
  `tby.quality_flags` enabled yields the `manual_override`, `clamped_at_limit` and
  `uncertain` sub-findings with the raw codes.

Integration (`api/tests/db`):

- `test_opc_ua_source.py`: the dataset run on the overridden node stores a `quality_flags`
  sub-finding with `sub = manual_override` and the raw code in its evidence.

## Out of scope

- Sub-findings for other sources' status vocabularies (PI, Canary, meter A/E, PMU STAT): only
  the OPC UA table is mapped here; the column and the check accept any code, so a later spec
  adds a table.
- OPC DA's 8-bit packed `QQSSSSLL` byte: the connector maps UA codes only (spec 023).
- Carrying codes through corrected layers: correction rows are computed and keep the
  four-state quality (`api/src/tabayyun/services/corrections.py`); the raw layer keeps codes.
- Masking or dropping override/clamped samples from the other checks: they remain `uncertain`
  as spec 023 decided.
- Web presentation of sub-findings beyond the findings list; alarm-rate and chattering KPIs
  (S17-4).
