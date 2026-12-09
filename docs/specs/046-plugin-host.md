# Spec 046 — Plugin host: Python checks from a manifest, run in a sandbox

Sprint 13, story S13-1 (first of two specs; the YAML check DSL is spec 047). Depends on:
- spec 027: check suites, the catalogue, `runs.checks`;
- spec 008: dataset runs and their executor;
- spec 002: the job queue;
- ADR-0009 and ADR-0025 (this spec's amendments to it).

Packages: `core/tabayyun-core` and `core/tabayyun-py` (plugin findings join the score),
`api/src/tabayyun/plugins/` (new), `api/src/tabayyun/` (settings, catalogue, suites, dataset
runs, jobs), `web/src/` (catalogue origin), `deploy/` (plugin worker, example plugin),
`docs/`.

## Goal

An operator puts a directory with a manifest and a Python file under `TABAYYUN_PLUGIN_DIR`.
Its checks appear in the catalogue as `plugin.<plugin>.<check>`, can be added to a suite with
parameters, and run on every series of the suite's dataset in a sandboxed child process of a
worker that serves the `plugins` queue. Their findings are stored, shown and scored exactly
like those of built-in checks. A plugin that crashes, hangs, eats memory or returns nonsense
costs that check on that series and nothing else.

## User story

As a data engineer at a utility, I write our "estimated-read share" rule as twenty lines of
Python, drop it on the server, and the data steward adds it to the "Feeders, hourly" suite
next to the built-in checks. I do not wait for a release, and the platform team does not
have to trust my code with the database password.

## Interface

### Plugin directory

`TABAYYUN_PLUGIN_DIR/<dir>/plugin.yaml` plus the Python files it names. Example
(`deploy/examples/plugins/example/`):

```yaml
id: example                 # ^[a-z][a-z0-9_]{0,31}$, unique among the plugins
name: Example checks
version: 1.0.0
checks:
  - id: round_numbers       # same pattern; full id plugin.example.round_numbers
    entry: checks:round_numbers      # module:function, module is a file in this directory
    dimension: plausibility # one of the seven dimensions
    summary: Flags windows where most values are whole multiples of a step.
    defaults:               # the parameters and their defaults; scalars only
      step: 1.0
      max_share: 0.8
      severity: medium
```

Unknown keys, a missing key, an id that does not match, a duplicate id, an entry whose module
file does not exist, a `defaults` value that is not a number, boolean or string: the plugin
is not loaded and is listed with the error. Manifests are read with `yaml.safe_load`, at
most 64 KiB. Plugin code is never imported by the API or the worker process itself.

### The check function (ADR-0025)

```python
def round_numbers(table: pyarrow.Table, params: dict, context: dict) -> list[dict]:
```

- `table`: the series' samples in the run's window, columns `ts` (int64 ns since the epoch,
  UTC), `value` (float64, null = missing) and `quality` (string, null where the source has
  none), sorted by `ts`.
- `params`: the manifest's defaults overlaid with the suite's overrides.
- `context`: `{"series": {"id", "name", "unit", "kind", "expected_interval_ns"},
  "window": {"start", "end"}, "now_ns"}`; absent metadata is `null`.
- returns findings: `{"window": {"start", "end"}, "severity": "low" | "medium" | "high" |
  "critical", "affected_fraction": 0..1, "summary": str, "evidence": dict}`. `severity`
  may be left out when the parameters have a `severity`; that one is used then.

The host builds each finding with the manifest's dimension and the check's full id;
`score_impact` is computed by the core from severity and affected fraction, as for built-in
checks.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `TABAYYUN_PLUGIN_DIR` | unset | the plugin directory; unset: no plugins |
| `TABAYYUN_PLUGIN_SANDBOX` | `required` | `required` or `relaxed`; `relaxed` is refused at start with `TABAYYUN_ENV=prod` |
| `TABAYYUN_PLUGIN_TIMEOUT_S` | 30 | wall clock for one check on one series |
| `TABAYYUN_PLUGIN_MEMORY_MB` | 2048 | address-space limit of the child |
| `TABAYYUN_PLUGIN_CPU_S` | 300 | CPU seconds of one child process |
| `TABAYYUN_WORKER_QUEUES` | unset | comma-separated queues this worker serves; unset: every queue, and `plugins` only if `TABAYYUN_PLUGIN_DIR` is set |

### API

- `GET /api/checks/catalogue`: every entry gains `origin` (`builtin` or `plugin`). A plugin
  entry is `{id, scope: "series", defaults, auto: {}, origin: "plugin", dimension, summary,
  plugin: {id, name, version}}`.
- `GET /api/plugins` (same role as the catalogue) → `{dir_configured, sandbox: {mode,
  layers: {rlimits, landlock, seccomp}, landlock_abi, usable}, plugins: [{id, name, version,
  checks: [full ids]}], errors: [{dir, error}]}`. `sandbox` describes the API's own host;
  the worker logs its own at start (`plugins.sandbox`).
- Suites (spec 027) accept plugin check ids. Parameters must be keys of the manifest's
  `defaults` with the same JSON type (a number for a number; `severity`, if present, one of
  the four); anything else is 422, as is a `plugin.` id that is not installed. A new suite's
  default check list stays the built-in checks.
- A run whose `checks` hold an enabled plugin check is queued on the `plugins` queue; every
  other run on `runs` as before.

### Core

`run_checks_multi` takes `extra_findings`: `{series_id: [{check_id, dimension, severity,
window, affected_fraction, summary, evidence}]}`. The core builds them with `Finding::new`,
refuses a `check_id` that does not start with `plugin.` or a series it was not given, and
adds them to that series' findings before scoring. The binding passes it through.

### Sandbox protocol

One child per plugin and run: `python -I -m tabayyun.plugins.child`, empty environment, own
session, working directory the plugin's directory. The parent sends a first frame with the
plugin's path, the limits and the sandbox mode; then, per check and series, a JSON frame
(entry, params, context) followed by the Arrow IPC stream of the samples; the child answers
each with one JSON frame: `{"findings": [...]}` or `{"error": "..."}`. Frames are
length-prefixed. The child applies the limits and the three layers of ADR-0025 after
importing `pyarrow` and before importing the plugin's module.

### Author's harness

`python -m tabayyun.plugins check <plugin dir>` validates the manifest and runs each check
with its defaults, in the sandbox, on a synthetic day of minute data from the core's
generator; it prints the findings and exits 0, or the error and exits 1.

## Behaviour

1. At start the API and the worker read the manifests. A directory that fails is logged
   (`plugins.load_failed`) and listed under `errors`; the others load. No directory, no
   plugins: everything behaves as before this spec.
2. Creating or changing a suite validates plugin checks against the manifests (422 with the
   reason); built-in checks are validated by the core as before.
3. Starting a run copies the suite's checks to the run. The queue is `plugins` if one of
   them is an enabled plugin check.
4. The executor, after reading the samples, runs each enabled plugin check on each series of
   the plan (single-series scope; a series without samples in the window is not passed).
   One child per plugin; the checks and series go through it one after the other.
5. The host validates what comes back: a list of at most 1000 findings; each with a window
   of integers `start < end` that overlaps the run's window (it is clipped to it), a finite
   fraction in 0..1, a known severity, a summary of 1 to 500 characters, an evidence object
   of at most 16 KiB as JSON. One invalid finding rejects the check's answer for that
   series.
6. A check on a series that fails is recorded in that series' `skipped` list as `{check,
   reason}` and the run goes on:
   - the plugin or the check is not installed on this worker: `not installed`;
   - the sandbox cannot be applied and the mode is `required`: `sandbox unavailable: <layer>`;
   - no answer within the timeout: the process group is killed, `timed out after 30 s`, and
     a new child serves what is left;
   - the child died (memory limit, CPU limit, crash): `plugin process ended (<signal or
     code>)`, new child likewise;
   - an exception in the check: `<Type>: <first line>`, at most 300 characters;
   - an invalid answer: what was wrong.
   After three dead or timed-out children of one plugin in a run, its remaining checks and
   series are skipped with `plugin stopped after 3 failures`.
7. The core receives the built-in configurations (plugin ids removed) and the valid plugin
   findings as `extra_findings`; findings, scores, score days, alerts and the inbox treat
   them like any other finding.
8. Inside the sandbox, with every layer active: opening a socket, writing or creating a file
   anywhere, reading a file outside the Python installation and the plugin directory
   (`/proc/<parent>/environ`, `/etc/passwd`), starting a program, and raising a limit all
   fail with an error the check can catch; the environment holds no `TABAYYUN_` variable.
9. Re-scoring a correction, threshold suggestions and baselines use built-in checks only:
   plugin ids are removed from the configurations they pass to the core.
10. The web's suite editor lists plugin checks with their summary and a "plugin" mark; the
    run report and the findings show plugin check ids like any other id.

## Acceptance criteria

- [ ] The example plugin's check is in `GET /api/checks/catalogue` with `origin: plugin`
      when `TABAYYUN_PLUGIN_DIR` points at `deploy/examples/plugins`, and absent without it.
- [ ] A suite with `plugin.example.round_numbers` runs on a dataset; the run's findings
      include the plugin's, with the manifest's dimension, and the series' score differs
      from the same run without the plugin check by the amount the scorer gives that
      finding.
- [ ] A run with an enabled plugin check is queued on `plugins`; a worker with
      `TABAYYUN_WORKER_QUEUES=plugins` executes it, a worker without the plugin directory
      and without the variable does not take it (shown with two worker processes locally,
      output recorded in this spec).
- [ ] Each denial of Behaviour 8 has a test that runs a plugin trying it, on a kernel with
      Landlock and seccomp; under `GITHUB_ACTIONS` a test fails if the sandbox is not
      usable, so that those tests cannot be skipped unnoticed in CI.
- [ ] Timeout, memory limit, crash, exception, invalid answer and "three failures" each have
      a test; in each the other series and checks of the run still get their results.
- [ ] `TABAYYUN_PLUGIN_SANDBOX=relaxed` with `TABAYYUN_ENV=prod` fails at start.
- [ ] Invalid manifests (each rule of the Interface) are listed under `errors` and do not
      stop the other plugins.
- [ ] `python -m tabayyun.plugins check deploy/examples/plugins/example` exits 0 and prints
      a finding.
- [ ] `make lint` and `make test` pass.

## Test cases

Unit (`core/tabayyun-core`): `extra_findings_join_the_score`,
`extra_findings_refuse_foreign_ids_and_series`.
Unit (`api/tests/test_plugins_manifest.py`): one test per manifest rule; parameter
validation by type.
Unit (`api/tests/test_plugins_sandbox.py`): the denials, the limits, the protocol (a plugin
written into `tmp_path` per test), the environment, `relaxed` in prod.
Integration (`api/tests/test_plugins_runs.py`, database): catalogue, suite validation (422s),
queue choice, a run with the example plugin and its score, a failing plugin beside a
working one, re-scoring without plugin ids.
Web (`web/src/__tests__/`): the suite editor shows a plugin check with its mark and summary.

## Out of scope

- The YAML check DSL (tier 1 of ADR-0009): spec 047, the second half of S13-1.
- SQL checks (tier 2) and the WASM lane: not on the sprint plan.
- Plugin checks on groups of series, and on stateless upload runs.
- Installing or removing plugins through the API or the web (ADR-0025).
- Running plugin checks when a correction is re-scored.
- A plugin worker on staging: the service is in the compose file behind a profile; staging
  does not enable it.
