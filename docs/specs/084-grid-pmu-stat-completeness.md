# Spec 084 — Grid pack 1: PMU STAT words, NASPI completeness attributes, market-interval counts

Sprint 18, story S18-1. Depends on: research 02 §4 (PMU/synchrophasor, NASPI PARTF), spec 023
(the four-state quality), spec 058 (the expected samples per local day), spec 076 (raw
`quality_code` beside the quality), spec 026 (the `csv_dir` source). Packages:
`core/tabayyun-core` (`quality.rs`, `frame.rs`, `checks/quality_flags.rs`,
`checks/completeness.rs`, `checks/sampling_regularity.rs`), `core/tabayyun-py`, `api`
(`connectors/csv_dir/`, `services/series.py`, `core.py`), `docs/`.

## Goal

A grid operator's synchrophasor series comes with the IEEE C37.118.2 STAT word in every
frame. Today the four-state quality only knows OPC UA status codes, so the STAT word cannot be
read: a PMU out of time sync or a PMU in test mode looks like a good value. This spec decodes
the STAT word into the four-state quality and reports its set bits as `tby.quality_flags`
sub-findings; reports the three NASPI PARTF completeness attributes (gap rate, mean gap size,
largest gap) from `tby.completeness`; and records that market-interval counts (a day with 95
instead of 96 quarter-hours, 92/100 on a clock-change day) are judged by
`tby.sampling_regularity`, with an hourly market day tested beside them. No new check id: the
catalogue keeps its 42 ids.

## User story

As a grid operations engineer I scan a PMU export and the run tells me that PT-101's phasor
stream lost its time sync for 20 minutes after 03:00 (a `sync_error` sub-finding with the raw
STAT word), that its frames are missing 2.4 % of the day with a mean gap of 3 minutes, and
that one day held 95 instead of 96 market intervals (15-minute MTU), so that I do not trust a
value that looks good but was measured on a PMU that was not synchronised, and I see the
completeness of the stream in the attributes NASPI asks for.

## Interface

### The STAT word (`core`, `quality.rs`)

`pmu_stat_quality(stat: u16) -> Quality` and `pmu_stat_flags(stat: u16) -> Vec<StatusFlag>`
(`pmu_stat_flag(stat) -> Option<StatusFlag>` is its first flag). A `StatusFlag` is the existing
`StatusFlag { kind, label }` of spec 076.

| Bits of the STAT word | Meaning | Quality | Flag (`kind`, `label`) |
|---|---|---|---|
| 15–14 = `00` | good measurement data | good (with the bits below clear) | — |
| 15–14 = `01` | PMU error, no information about the data | bad | `pmu_error`, `PMU error` |
| 15–14 = `10` | PMU in test mode / absent data tags inserted | uncertain | `test_mode`, `test mode` |
| 15–14 = `11` | PMU error, do not use the values | bad | `pmu_error`, `PMU error` |
| 13 = 1 | not in sync with a UTC-traceable time source | uncertain | `sync_error`, `no time sync` |
| 5–4 = `01` / `10` / `11` | time unlocked 10–100 s / 100–1000 s / over 1000 s | uncertain | `unlocked_time`, `time unlocked 10–100 s` (100–1000 s, over 1000 s) |
| 12 = 1 | data sorted by arrival, the timestamp was replaced | uncertain | `sorted_by_arrival`, `sorted by arrival` |
| 10 = 1 | configuration changes within a minute | unchanged | `config_change`, `configuration change` |
| 9 = 1 | data modified downstream (PDC) | unchanged | `data_modified`, `data modified` |
| 11, 3–0 | trigger detected, trigger reason | unchanged | — (events, not flags) |

`pmu_stat_flags` lists **every** set flag, most severe first, in the order of the table
(`pmu_error`, `test_mode`, `sync_error`, `unlocked_time`, `sorted_by_arrival`,
`config_change`, `data_modified`); a word can hold several. A word whose only set bits are
the trigger bits (11 and 3–0) has no flag and is `good`.

### The vocabulary of the raw codes (`frame.rs`, `services/series.py`)

`SeriesMeta` gains `status_codes: Option<StatusCodes>` with `StatusCodes { OpcUa (default),
C37_118 }` (JSON `opc_ua` / `c37_118`). It travels as the key `status_codes` of a series'
`metadata` object (like `ac_capacity` and `compression`), validated on PATCH (`422`,
`metadata.status_codes: must be one of opc_ua, c37_118`), and is passed to the core by
`meta_for_core`; a stored value the core would refuse is ignored (codes read as OPC UA), as
for the other metadata keys. `None` and `opc_ua` read the codes as OPC UA status codes;
`c37_118` reads them as the low 16 bits of the STAT word.

### `tby.quality_flags` sub-findings for the STAT word

With `status_codes: c37_118`, the check reads the frame's normalised `quality_code` as the
STAT word (a code above `0xFFFF` is not a STAT word and gives no sub-finding). One finding
per contiguous **run** of samples whose primary flag (`pmu_stat_flag`) has the same `kind`,
at most `max_run_findings` (100) per frame, in time order, independent of the share
thresholds, exactly as the OPC UA sub-findings of spec 076:

- `check_id` `tby.quality_flags`, dimension `validity`, severity `medium` (fixed), window of
  the run as the share findings, `affected_fraction` `run_samples / n`.
- `summary`: `<run_samples> samples flagged '<label>' by the PMU STAT word (0x<code>): <why>`
  with the word of the run's first sample as 4 hex digits; `<why>` by kind: `pmu_error` "the
  PMU reported an error and the values cannot be used", `test_mode` "the PMU is in test mode
  and the values must not be used", `sync_error` "the PMU is not in sync with a UTC-traceable
  time source", `unlocked_time` "the time source was unlocked, so the timestamps may be off",
  `sorted_by_arrival` "the timestamp was replaced by the arrival order", `config_change` "the
  configuration changes within a minute", `data_modified` "the data was modified downstream
  (PDC)".
- `evidence`: `{"sub": kind, "label": label, "status_code": <u16 of the run's first sample>,
  "quality": <pmu_stat_quality of that word: good | uncertain | bad>, "protocol": "c37_118",
  "run_samples": <n>, "runs": <runs of this kind in the window>, "share": <samples of this
  kind / n>}`.
- The share findings and the metrics stay as they are: the connector sets the four-state
  `quality` from the same word (below), so a run of `bad` words also counts in `bad_share`.

### The `csv_dir` source: `stat_column` (spec 026)

`CsvDirConfig` gains `stat_column: str | None` (default none): a long layout's column holding
the STAT word of each row, decimal or `0x`-prefixed hexadecimal in a CSV, a number in a
Parquet file. It cannot be set with `layout: wide` (`stat_column needs the long layout`), with
`quality_column` (`stat_column and quality_column cannot both be set`) or to the same name as
another column (`must differ`). The reader decodes each row's word with the core
(`core.pmu_stat_quality`), writes the decoded `quality` text and keeps the raw word as
`quality_code: uint32` in the series table; the ingest job writes that table to the cache, so
the word travels to the check with the quality. A cell without a word (empty) has no code and
no quality text (read as good, as a row without a quality cell); a cell that is not a word of
0..0xFFFF is refused naming the column.

### `tby.completeness`: the NASPI attributes

Beside `completeness` and `gap_count`, the check records per run:

- `gap_rate` — the share of the expected samples that did not arrive (`1 − completeness`,
  clamped to 0..1);
- `mean_gap_ns` — the mean duration of the gaps (0 without a gap), the sum of the gap
  durations (`gap_total_ns`) divided by the count;
- `largest_gap_ns` — the longest gap (0 without a gap).

The summary finding (when completeness is below `min_completeness`) carries the three as
`gap_rate`, `mean_gap_ns` and `largest_gap_ns` in its evidence. Nothing else changes: the same
gaps, the same findings.

### Market-interval counts

`tby.sampling_regularity` (spec 058) already judges the samples of every local day of its
`timezone` against the day's length divided by the expected interval: 96 quarter-hours, 92/100
on a clock-change day, 48 half-hours, 24 hours — a market day with 95 instead of 96 intervals
is one finding. This spec adds the hourly market time unit (24 intervals, a day with 23
flagged) as a test beside the quarter-hour cases and names the market time units in the
catalogue. No parameter or behaviour changes.

## Behaviour

1. `pmu_stat_quality` maps the STAT word as the table above: data-error field `01` and `11`
   `bad`, `10`, sync, unlocked time and sorting by arrival `uncertain`, everything else `good`;
   bits 10 and 9 and the trigger bits do not change the quality.
2. `pmu_stat_flags` returns every set condition as one flag in severity order; a word with
   only trigger bits has none; `pmu_stat_flag` returns the first.
3. A frame whose series metadata says `status_codes: c37_118` and whose `quality_code` holds
   STAT words gives one `tby.quality_flags` sub-finding per run of the same primary flag, with
   the evidence of the interface; codes above `0xFFFF` and words without a flag give none; the
   run counts (`runs`, `share`) cover the whole window, the cap is `max_run_findings`.
4. A frame without `status_codes` (or `opc_ua`) reads its codes as OPC UA: the spec 076
   behaviour is unchanged, and STAT words (bits 15–4 clear in the upper word) carry no OPC UA
   flag.
5. `status_codes` is validated on PATCH (`metadata.status_codes`), passed to the core by
   `meta_for_core`, and refused by the core when a frame is built with another value.
6. A `csv_dir` source with `stat_column` decodes the quality from the word, keeps the word in
   `quality_code` of its series tables (uint32), and refuses a file whose STAT cell is not a
   word of 0..0xFFFF, naming the column; a missing cell is no code.
7. `tby.completeness` adds the three metrics and the three evidence keys; values as defined
   above; the findings are the same as before.
8. A local day with 95 instead of 96 quarter-hour intervals (and an hourly market day with 23
   instead of 24) is one `tby.sampling_regularity` finding; DST days keep 92/100 and 23/25.

## Acceptance criteria

- [x] A C37.118 fixture (a long CSV with a `stat` column and a Parquet file) is decoded: the
      quality follows the table and `quality_code` holds the word; the api test covers
      `0x0000`, `0x2000`, `0x4000`, the trigger bit alone and an empty cell.
- [x] A day with 95 instead of 96 intervals is flagged (`normal_day_missing_an_interval_is_flagged`
      of spec 058), and an hourly market day with 23 instead of 24 is flagged
      (`hourly_market_day_with_23_intervals_is_flagged`).
- [x] `tby.quality_flags` gives STAT-word sub-findings for a `c37_118` series: sync error,
      test mode, PMU error (quality `bad`), unlocked time, configuration change; runs split by
      kind; the cap holds; OPC UA series are unchanged.
- [x] `tby.completeness` reports `gap_rate`, `mean_gap_ns`, `largest_gap_ns` as metrics and in
      the summary finding's evidence.
- [x] `status_codes` is validated, ignored when stored invalid, and reaches the core via
      `meta_for_core`; the core refuses another value.
- [x] The catalogue describes the STAT decoding, the sub-findings of check 6 and the
      completeness attributes of check 1.

## Test cases

Core (`quality::tests`): `pmu_stat_quality_and_flags`.
`checks::quality_flags::tests`: `pmu_stat_sub_findings_from_codes`,
`pmu_stat_pmu_error_is_bad_and_carries_its_quality`, `pmu_stat_runs_split_by_kind_and_are_capped`,
`pmu_codes_need_the_c37_118_metadata`.
`checks::completeness::tests`: `naspi_completeness_attributes_are_metrics`,
`detected_gap_attributes_mean_and_largest_over_two_gaps`.
`checks::sampling_regularity::tests`: `hourly_market_day_with_23_intervals_is_flagged`.
Bindings (`core/tabayyun-py/tests/test_bindings.py`):
`test_spec_084_pmu_stat_words_and_naspi_completeness`.
API: `tests/test_csv_dir.py` (`test_stat_column_decodes_the_pmu_stat_word`,
`test_stat_column_rules_and_refused_words`), `tests/test_status_codes.py`.

## Out of scope

- A C37.118 frame parser (binary data frames): a PMU export arrives as CSV/Parquet with the
  STAT word as a column; a native frame reader is its own story.
- State-estimation residual import, CGMES SHACL validation, TVE (S18 and later, roadmap).
- Filtering bad-quality samples out of other checks by STAT bit; the quality does that.
- A UI for the sub-findings and the completeness attributes (console, later).
