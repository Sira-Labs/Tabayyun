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

- [x] The example plugin's check is in `GET /api/checks/catalogue` with `origin: plugin`
      when `TABAYYUN_PLUGIN_DIR` points at `deploy/examples/plugins`, and absent without it.
- [x] A suite with `plugin.example.round_numbers` runs on a dataset; the run's findings
      include the plugin's, with the manifest's dimension, and the series' score differs
      from the same run without the plugin check by the amount the scorer gives that
      finding.
- [x] A run with an enabled plugin check is queued on `plugins`; a worker with
      `TABAYYUN_WORKER_QUEUES=plugins` executes it, a worker without the plugin directory
      and without the variable does not take it (shown with two worker processes locally,
      output recorded in this spec).
- [x] Each denial of Behaviour 8 has a test that runs a plugin trying it, on a kernel with
      Landlock and seccomp; under `GITHUB_ACTIONS` a test fails if the sandbox is not
      usable, so that those tests cannot be skipped unnoticed in CI.
- [x] Timeout, memory limit, crash, exception, invalid answer and "three failures" each have
      a test; in each the other series and checks of the run still get their results.
- [x] `TABAYYUN_PLUGIN_SANDBOX=relaxed` with `TABAYYUN_ENV=prod` fails at start.
- [x] Invalid manifests (each rule of the Interface) are listed under `errors` and do not
      stop the other plugins.
- [x] `python -m tabayyun.plugins check deploy/examples/plugins/example` exits 0 and prints
      a finding.
- [x] `make lint` and `make test` pass.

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

## Implementation notes

Written with the implementation (2026-12-09); measured on Linux 6.18 (x86_64, Landlock ABI 7),
Python 3.13, PyArrow 26, four cores.

### Deviations from the text above, and why

1. **The child's command line** is `python -I -c "<bootstrap>"`, not `python -I -m
   tabayyun.plugins.child`. The bootstrap appends two directories to `sys.path` (where the
   parent imports `tabayyun` and `pyarrow` from) and calls `tabayyun.plugins.child.main()`.
   Isolated mode drops `PYTHONPATH`, so `-m` alone finds the module only when the package is
   installed in the interpreter's own site-packages. The parent's whole `sys.path` is not
   passed on: its first entry is the worker's working directory, which would then be on the
   Landlock allow-list together with an `.env` file in it.
2. **The first frame is answered.** The child replies to it with a start-up report
   (`{"ready": true, "layers", "landlock_abi", "errors", "readable"}`, or `{"error":
   "sandbox unavailable: <layer>", ...}` before it exits). The parent takes the layers from
   it and refuses a child that reports a missing layer when the mode is `required`. A frame
   is an 8-byte big-endian length and the payload.
3. **The database tests are in `api/tests/db/test_plugins_runs.py`**, where the database
   fixtures are, not in `api/tests/`.
4. **A suite's checks carry `origin` and `installed`** in the API's answers. A plugin check
   whose plugin was removed is still listed (`installed: false`, its stored parameters as
   overrides); before, a check the catalogue did not know was left out of the answer. The
   web's suite page shows it with a note; its edit form says that saving removes it.
5. **The seccomp deny-list is longer than ADR-0025 names.** Added: `fork`, `vfork` and
   `clone` without `CLONE_THREAD` (`clone3` answers `ENOSYS`, so the C library falls back to
   `clone`), so "starting a program" fails at the fork and a plugin cannot fork-bomb the
   worker's uid; signals to any process but itself (`kill`, `tgkill`, `rt_sigqueueinfo`,
   `rt_tgsigqueueinfo` by pid, `tkill` and `pidfd_send_signal` entirely), which holds also on
   kernels before Landlock's signal scoping; `chmod`, `chown`, extended attributes and file
   times, which Landlock does not cover; `socketpair`, `connect`, `bind`, `listen`, `accept`;
   kernel modules, `kexec`, `perf_event_open`, `userfaultfd`, `open_by_handle_at`,
   `pidfd_getfd`, `chroot`. A call through another architecture's entry (32-bit on x86_64)
   ends the process; the x32 numbers get `EPERM`.
6. **One thread is outside the Landlock domain.** Landlock restricts the calling thread and
   what it starts. Importing PyArrow starts jemalloc's purge thread (`jemalloc_bg_thd`)
   before the sandbox is up; it opens no files and is accepted by name. Any other thread
   that exists at that point fails the Landlock layer. seccomp is installed with `TSYNC` and
   covers every thread. Landlock ABI 8's thread synchronisation is not used (not available
   on the kernel this was written on).
7. **The memory limit usually shows as an exception**, not a dead process: `bytearray(4 GiB)`
   under a 1 GiB limit gives `MemoryError`, an Arrow allocation `ArrowMemoryError`; both are
   recorded like any exception of the check and the child stays up. The CPU limit ends the
   process: `plugin process ended (SIGXCPU)`. The CPU seconds are those of one child, which
   serves all checks and series of its plugin in a run.
8. **Two reasons the list of Behaviour 6 does not have:** `invalid parameters: …` when the
   manifest on the worker does not take the suite's parameters (the API and the worker hold
   different versions of the plugin), and `invalid answer: larger than 8 MiB`, for which the
   child is killed (its stream cannot be read on) and which counts as one of the three
   failures.
9. **More is refused in a finding than Behaviour 5 lists**, so that one plugin cannot fail the
   run in the core's JSON parser or in Postgres: unknown keys, text with a NUL character or
   half a surrogate pair in `summary` or `evidence`, integers beyond 64 bits and non-finite
   numbers in `evidence`, nesting deeper than 32 levels. NaN and Infinity in the answer's
   JSON are refused when it is parsed.
10. **Alert rules accept plugin check ids** by their shape (`plugin.<plugin>.<check>`). The
    alert form lists the catalogue, which now holds the plugin checks; without this, choosing
    one was a 422.
11. **Threshold suggestions leave plugin checks out by not counting their signals**
    (`suggestions.tally`); they pass no configurations to the core. Baselines needed no
    change: `learned_thresholds` walks the core's catalogue and never sees a run's or a
    suite's checks. Re-scoring logs the plugin checks under `left_out`.
12. **`relaxed` in prod is refused by a validator of the settings**, so the worker refuses to
    start as well; `require_secrets_in_prod` is called by the API only.
13. **The harness's synthetic day** is the core generator's day with its faults `gap`,
    `flatline`, `spikes` and `nans`, and three hours rounded to whole numbers; without the
    rounding the example check finds nothing and the eighth acceptance criterion could not
    hold. Findings are printed in the shape the core receives.
14. **The child is killed with its worker** (`PR_SET_PDEATHSIG`): a worker that dies in the
    middle of a check would otherwise leave a sleeping plugin behind.
15. **The child's environment is empty when it starts**; CPython itself then sets
    `LC_CTYPE=C.UTF-8` (locale coercion). No variable of the worker reaches it.
16. **Core:** the findings join through `MultiOutput::add_extra` (called by the binding
    between `run_multi` and scoring) instead of a new parameter of `Registry::run_multi`,
    which the CLI also calls. It also refuses an empty or reversed window and a fraction
    outside 0..1.
17. **Compose:** the default `worker` service names its queues
    (`TABAYYUN_WORKER_QUEUES=runs,maintenance,mail,fetch`), so that a `TABAYYUN_PLUGIN_DIR`
    someone puts into `.env` does not make it serve `plugins` without the mount. The api
    service always mounts `${TABAYYUN_PLUGINS_DIR:-./plugins}` read-only and sets
    `TABAYYUN_PLUGIN_DIR=/plugins`; a missing host folder is created empty by Docker, which
    loads no plugins.
18. **The queue names are written twice** (`settings.QUEUES` and `jobs.names.QUEUES`): the
    jobs package reads the settings when it is imported. A test keeps them equal.
19. **Web:** in the form of a new suite plugin checks are off (the API's default list is the
    built-in checks; the form sends its own list). The run report shows a skipped plugin
    check as `<id> did not run: <reason>`, once per check and reason with the number of
    series. `stats.skipped_checks` now holds two shapes: `{series_id, check_id, missing}`
    from the core and `{series_id, check, reason}` from the plugin host.

### After the review of PR 150 (2026-12-11)

- **Manifests:** anchors, aliases, merge keys and explicit tags are refused before
  anything is built from the YAML. Forty lines of nested merges of aliases otherwise grow
  until the API or the worker runs out of memory while it loads the registry (seen: the
  test process was killed by the kernel on the old code). A plain value that looks like a
  date but names none (`2026-02-30`) is a manifest error; before, `datetime`'s `ValueError`
  escaped and the API did not start.
- **Truncation:** Landlock forbids it only from ABI 3. The choice was to deny `truncate`
  and `ftruncate` in the seccomp filter on every kernel instead of requiring ABI 3, so that
  kernels 5.13 to 6.1 (ABI 1 and 2, Ubuntu 22.04 among them) keep a complete sandbox. With
  `relaxed`, Landlock below ABI 3 without seccomp is reported as not active. Tested by a
  child that is told the ABI is 1 or 2 and builds that ABI's ruleset on this kernel, which
  also covers the smaller ruleset attribute listed under "Not verified" below.
- **Entry modules** are loaded from the manifest's file under a private name
  (`_tabayyun_plugin_<module>`), not through `import`: a plugin file named like a module
  the child already imported (`json.py`) used to be ignored in favour of the cached one.
- **A process the host cannot start** (`Popen` fails) is no longer one of the three
  failures: the start is tried twice per check, the check is skipped with `plugin process
  did not start (<error>)`, and the next check tries again.
- **The watchdog** of an exchange acts only while that exchange waits: a timer that fires
  as the answer arrives no longer kills the child under the next exchange.
- **The stderr tail** is read after the child is closed and its pipe drained.
- An exception whose `__str__` raises is recorded by its type name and the child stays up.
- The harness reports invalid settings (`relaxed` in prod) as one line and exit code 1.
- The example check buckets hours before 1970 downwards and counts as affected only the
  part of a finding inside the run's window.

### A run that waits on `plugins` with no worker serving it

It stays `queued`. The reaper (`tabayyun_reap_stale_runs`) fails only runs that have been
`running` for more than 30 minutes; nothing ends a queued run. `GET /healthz` counts its job
under `queue.pending`. A scheduled suite does not pile up: while a run of the suite is queued
or running, the scheduler starts no other (`suite.skipped_busy`, spec 027). The run starts
when a worker that serves `plugins` comes up. `deploy/README.md` says so.

### Known limits of this implementation

- No budget for the plugin checks of a run as a whole. They run before the core's checks,
  one series after the other, and the run is `running` meanwhile: a suite whose plugin
  checks need more than 30 minutes in total is ended by the reaper as `worker lost`
  (as any run that long is). The three-failures rule bounds only what timeouts cost.
- A worker reads the manifests once, when it starts; so does the API. A changed plugin
  needs both restarted.
- Plugins of one worker share its Python environment: a plugin can import whatever is
  installed there, and can read (not change) the other files of the Python installation.

### Measured

`python -m tabayyun.plugins check ../deploy/examples/plugins/example` (exit 0; trimmed):

```
plugins.child_started  landlock_abi=7 layers={'rlimits': True, 'landlock': True, 'seccomp': True} plugin=example start_ms=132
{
  "plugin": {"id": "example", "name": "Example checks", "version": "1.0.0"},
  "sandbox": {"mode": "required", "layers": {"rlimits": true, "landlock": true, "seccomp": true}, "landlock_abi": 7},
  "samples": 1368,
  "window": {"start": 1700000000000000000, "end": 1700086340000000001},
  "checks": [{"check": "plugin.example.round_numbers", "findings": [{
      "check_id": "plugin.example.round_numbers", "dimension": "plausibility", "severity": "medium",
      "window": {"start": 1700060400000000000, "end": 1700071200000000000},
      "affected_fraction": 0.12508686587908124,
      "summary": "100% of 145 values are whole multiples of 1 over 3 h",
      "evidence": {"step": 1.0, "max_share": 0.8, "n_round": 145, "n_values": 145, "share": 1.0}}]}]
}
```

The same command gives the same result as uid 65534 without capabilities, and as uid 10001
in a Docker 29.9 container with its default seccomp profile and `--pids-limit 256 --memory 6g
--cpus 2` (the host's Python mounted into it; the published image was not built here).

Child start-up (spawn, import PyArrow, the three layers, start-up report), 20 starts: median
178 ms, 118 to 213 ms. Per series for a check that returns nothing (serialise, pipe, read,
call, answer, validate), median of 20:

| Samples | Arrow size | Per series |
|---|---|---|
| 1 440 | 0.03 MB | 0.5 ms |
| 100 000 | 2.4 MB | 3.9 ms |
| 1 000 000 | 24 MB | 41 ms |
| 10 000 000 | 240 MB | 643 ms |

### Third acceptance criterion: two workers

Local Postgres (`deploy/compose.dev.yaml`), the API in dev sign-in mode without inline jobs
and with `TABAYYUN_PLUGIN_DIR=deploy/examples/plugins`. Worker A has neither
`TABAYYUN_PLUGIN_DIR` nor `TABAYYUN_WORKER_QUEUES`; worker B is started 25 s after the
suite's run was created, with `TABAYYUN_WORKER_QUEUES=plugins` and the plugin directory.
Output of the script, trimmed:

```
== worker A: no TABAYYUN_PLUGIN_DIR, no TABAYYUN_WORKER_QUEUES
23:08:18 [info ] worker.start concurrency=2 queues=['runs', 'maintenance', 'mail', 'fetch'] revision=0027
upload run (queue runs): succeeded - executed by worker A
plugin checks in the catalogue: ['plugin.example.round_numbers']
suite run created: 0b3aca9f-c303-4441-94a2-3ebd46559c75 queued
25 s later, with worker A alone: queued
== the job, while only worker A runs          (queue | task | status, from procrastinate_jobs)
runs | tabayyun.run_checks | succeeded
plugins | tabayyun.run_checks | todo
== worker B: TABAYYUN_WORKER_QUEUES=plugins, TABAYYUN_PLUGIN_DIR set
with worker B (TABAYYUN_WORKER_QUEUES=plugins): succeeded skipped_checks: []
finding: plugin.example.round_numbers plausibility medium 0.3 - 100% of 360 values are whole multiples of 1 over 6 h
== worker B log
23:08:51 [info ] worker.start concurrency=2 queues=['plugins'] revision=0027
23:08:51 [info ] plugins.sandbox errors={} landlock_abi=7 layers={'rlimits': True, 'landlock': True, 'seccomp': True} mode=required plugins=['example'] usable=True
23:08:51 [info ] run.started kind=dataset run_id=0b3aca9f-c303-4441-94a2-3ebd46559c75
23:08:51 [info ] plugins.child_started landlock_abi=7 layers={'rlimits': True, 'landlock': True, 'seccomp': True} plugin=example start_ms=193
23:08:51 [info ] run.finished groups=0 groups_skipped=0 kind=dataset n_findings=1 n_findings_new=1 n_series=1 run_id=0b3aca9f-c303-4441-94a2-3ebd46559c75
== lines of worker A that name the suite's run: 0
== worker A log (runs it did take)
23:08:22 [info ] run.started run_id=7804cae7-4a30-4eb0-b7cc-f9446953e82a
23:08:22 [info ] run.finished cached=True n_findings=0 n_findings_merged=0 n_findings_new=0 n_samples=360 run_id=7804cae7-4a30-4eb0-b7cc-f9446953e82a
runs | tabayyun.run_checks | succeeded
plugins | tabayyun.run_checks | succeeded
```

The demonstration was repeated on the final code on 2026-12-11 with the same result.

### Test runs on the final code (2026-12-11)

- `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`: clean; `cargo test`: 375
  unit tests of the core and the other targets pass. Binding tests (`core/tabayyun-py`): 24 pass.
- `ruff check`, `ruff format --check`, `mypy`: clean.
- `pytest` with the database: 1815 passed, none skipped (17 min 37 s); without it: the
  database tests skip and the rest pass. The plugin tests (150) also pass as uid 65534
  without capabilities.
- Web: `pnpm lint` (the known warning in `FindingsTable.tsx`), `pnpm test` 520 passed in 65
  files, `pnpm build`.

### Not verified

- The sandbox inside the published image (`python:3.15-slim`, uid 10001): the image was not
  built here. A Docker container with the default seccomp profile and that uid was tried
  with the host's Python, see above.
- aarch64: the system call numbers are checked against the kernel's generic header and the
  filter against a small interpreter in the tests; it never ran on an ARM machine.
- Kernels with a Landlock ABI below 7 (the smaller ruleset attributes of ABI 1 to 5) and
  kernels without Landlock: the latter is only simulated in a test (a child that is told
  the ABI is 0).
- That the GitHub runner has Landlock and seccomp: `test_the_sandbox_is_usable_in_ci` fails
  there if it does not.
- CapRover and the staging stack: no plugin worker was deployed.
