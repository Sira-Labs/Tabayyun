# Writing a plugin check

A plugin adds checks to Tabayyun without a release (spec 046, ADR-0009 and ADR-0025). It is a
folder with a manifest and a Python file. The operator puts it on the server; its checks then
appear in the catalogue as `plugin.<plugin>.<check>`, can be added to a suite with
parameters, and run on every series of the suite's dataset. Their findings are stored, shown,
alerted on and scored like those of the built-in checks.

A working example is in [`deploy/examples/plugins/example`](../deploy/examples/plugins/example).

## The folder

```
round_checks/
  plugin.yaml
  checks.py
```

The folder's name does not matter; the `id` in the manifest does.

## The manifest: `plugin.yaml`

```yaml
id: example                 # ^[a-z][a-z0-9_]{0,31}$, unique among the plugins
name: Example checks
version: "1.0.0"            # text: quote it, or YAML reads 1.0 as a number
checks:
  - id: round_numbers       # same pattern; the full id is plugin.example.round_numbers
    entry: checks:round_numbers      # module:function; the module is a .py file in this folder
    dimension: plausibility # completeness, timeliness, validity, accuracy, consistency,
                            # plausibility or integrity: the dimension its findings count on
    summary: Flags windows where most values are whole multiples of a step.
    defaults:               # the parameters and their defaults; numbers, booleans and text
      step: 1.0
      max_share: 0.8
      severity: medium
```

Rules. A manifest that breaks one is not loaded; `GET /api/plugins` lists the folder with the
reason and the other plugins load.

- Exactly the keys shown: `id`, `name`, `version`, `checks`, and per check `id`, `entry`,
  `dimension`, `summary`, `defaults`. An unknown or a missing key is an error. A check
  without parameters writes `defaults: {}`.
- `id` of the plugin and of each check: lower-case letters, digits and `_`, starting with a
  letter, at most 32 characters. A check id is listed once; a plugin id is used by one folder
  (of two folders with the same id, the first in alphabetical order loads).
- `entry` is `module:function`; `<module>.py` must be a file in the plugin's folder (not a
  link to somewhere else).
- `summary`: 1 to 500 characters. It is shown in the suite editor.
- A default is a number, a boolean or text of at most 256 characters; no lists, objects or
  nulls. The type of the default is the type a suite may set: a number for a number, and so
  on. A parameter named `severity` must be one of `low`, `medium`, `high`, `critical`.
- At most 100 checks and 64 KiB. The file is read with a safe YAML loader.

## The check function

```python
import pyarrow as pa


def round_numbers(table: pa.Table, params: dict, context: dict) -> list[dict]:
    ...
```

- `table`: the samples of one series in the run's window, sorted by time.

  | Column | Type | Meaning |
  |---|---|---|
  | `ts` | int64 | nanoseconds since the epoch, UTC |
  | `value` | float64 | null where the value is missing (never NaN) |
  | `quality` | string | `good`, `uncertain`, `bad` or `estimated`; null where unknown |

- `params`: the manifest's defaults overlaid with what the suite sets.
- `context`:

  ```python
  {
      "series": {"id": "…", "name": "…", "unit": "bar", "kind": "measurement",
                 "expected_interval_ns": 60000000000},   # null where the series has none
      "window": {"start": 1767225600000000000, "end": 1767312000000000000},  # [start, end)
      "now_ns": 1767311999999999999,
  }
  ```

- The return value is a list of findings (an empty list: nothing found), each

  ```python
  {
      "window": {"start": ..., "end": ...},   # integers, ns; start < end
      "severity": "medium",                   # low, medium, high or critical
      "affected_fraction": 0.25,              # 0..1: the part of the run's window affected
      "summary": "92% of 180 values are whole multiples of 1 over 3 h",
      "evidence": {"share": 0.92, "n_values": 180},
  }
  ```

  `severity` may be left out when the parameters have a `severity`; that one is used then,
  so a suite can set it.

The function is called once per series. A series without samples in the window is not
passed. The check's full id and the manifest's dimension are added by the host. The score
impact is `weight(severity) × affected_fraction` (critical 1.0, high 0.6, medium 0.3, low
0.1), computed by the core as for built-in checks.

What the host accepts. One finding that breaks a rule rejects the check's whole answer for
that series; the reason is recorded with the run.

- at most 1000 findings, and an answer of at most 8 MiB as JSON;
- only the five keys above;
- `window` with integer `start` and `end`, `start < end`, overlapping the run's window (it is
  clipped to it);
- `affected_fraction` a number from 0 to 1 (not NaN, not a boolean);
- `summary` 1 to 500 characters: write a plain sentence with the numbers in it;
- `evidence` a JSON object of at most 16 KiB: plain numbers, text, booleans, lists and
  objects. Convert Arrow and NumPy scalars first (`.as_py()`, `float(x)`); NaN and infinity
  are not JSON.

Keep the function pure: the same samples and parameters give the same findings. Raise an
exception for parameters that make no sense; its type and first line are recorded.

## The sandbox

Plugin code runs in a child process of the worker, never in the worker or the API. Before it
loads your module, the child has imported PyArrow and restricted itself (ADR-0025):

| You cannot | Because |
|---|---|
| open a socket, connect, listen | seccomp denies new sockets; Landlock denies TCP |
| write, create, rename, delete or truncate a file anywhere, or change its mode or times | Landlock allows no writes; seccomp denies truncation and metadata changes; file size limit 0 |
| read a file outside the Python installation and your plugin's folder (`/etc`, `/proc`, `/tmp`, the cache, other plugins) | Landlock's allow-list |
| start a program or fork (`subprocess`, `os.system`, `multiprocessing`) | seccomp |
| see the server's environment | the child starts with an empty one |
| raise a limit, trace or signal another process, mount, enter a namespace, use `io_uring`, `bpf` or kernel keyrings | seccomp |

Each of these fails with an error your code can catch (usually `PermissionError`). You can
still import the standard library, PyArrow (`pyarrow.compute`, group-by and joins included)
and any package installed in the server's Python environment, read data files you ship in
your folder, and start threads. `print` goes to the child's stderr, which the worker keeps
only as a short tail for its log; it does not disturb the results.

Temporary files do not work. Time zone data outside the Python installation is not readable;
work with the integer timestamps, or with `zoneinfo` if the `tzdata` package is installed.
The process is reused for the other series and checks of your plugin in the same run, so
module-level state stays between calls: do not rely on it and do not grow it.

Limits (the operator's settings; the defaults are shown):

| Limit | Default | When it is hit |
|---|---|---|
| wall clock for one check on one series, `TABAYYUN_PLUGIN_TIMEOUT_S` | 30 s | the process is killed: `timed out after 30 s` |
| address space of the process, `TABAYYUN_PLUGIN_MEMORY_MB` | 2048 MiB | an allocation fails: `MemoryError` (or the process ends) |
| CPU seconds of one child process, `TABAYYUN_PLUGIN_CPU_S` | 300 s, shared by all checks and series that child serves; a replacement started after a failure gets a fresh allowance | `plugin process ended (SIGXCPU)` |

The address-space limit counts reserved memory, not used memory, which is why it is higher
than what a check should need.

There is no budget for all plugin checks of a run together, and a run that is still running
after 30 minutes is ended as `worker lost` (the stale-run reaper). A check that needs seconds
per series is too slow for a dataset of hundreds of series: aim for milliseconds.

## What a failure costs

A check that fails on a series is listed in the run's skipped checks with the reason, and
the run goes on: the other series, the other checks and the built-in checks keep their
results.

| Reason | Meaning |
|---|---|
| `ValueError: step must be above 0` | your function raised; type and first line |
| `invalid answer: finding 0: …` | the answer broke a rule above |
| `timed out after 30 s` | no answer in time; the process was killed |
| `plugin process ended (SIGKILL)` / `(exit code 1)` | the process died |
| `plugin process did not start (BlockingIOError)` | the server could not start a process (out of memory or process slots); not the plugin's fault, not counted as a failure, tried again with the next check |
| `plugin stopped after 3 failures` | three dead or timed-out processes of this plugin in one run: its remaining checks and series were skipped |
| `not installed` | the worker that ran the suite does not have the plugin or the check |
| `invalid parameters: …` | the worker's manifest does not take the suite's parameters (a version that differs from the API's) |
| `sandbox unavailable: landlock` | the host cannot build the sandbox, and the server requires it |

## Trying a plugin

```sh
cd api
uv run python -m tabayyun.plugins check ../deploy/examples/plugins/example
```

validates the manifest and runs every check with its defaults, in the same sandbox, on a
synthetic day of minute data from the core's generator. That day has a gap, a flat stretch,
spikes, missing values and three hours of whole numbers, so that a check has something to
find. It prints a JSON report with each check's findings (in the shape the core gets) and
exits 0; for an invalid manifest, or when a check does not run, it prints the error and
exits 1. `TABAYYUN_PLUGIN_TIMEOUT_S` and the other variables apply.

On a development machine without Landlock (macOS, an old kernel) set
`TABAYYUN_PLUGIN_SANDBOX=relaxed`: the check then runs with the layers that exist. A
production server refuses that setting.

## Installing it

The operator's steps are in [`deploy/README.md`](../deploy/README.md#plugin-checks): copy the
folder into the plugin directory, enable the plugin worker, restart the API and that worker.
Plugins are not uploaded through the API or the web: code that runs on the server arrives
the way the server's own code does. After the restart the check is in the suite editor, off
until someone adds it to a suite.

A new version of a plugin is the same steps with the changed folder. Keep the ids and the
parameter names of checks that suites use: a suite that sets a parameter the new manifest
no longer has gets `invalid parameters` instead of findings, and a suite whose check is gone
shows it as not installed.

## Parameters per series

A suite can give a plugin check other parameters on some series, or leave it out on them,
with rules per series (`for_each` in the suite's YAML form, `rules` in the JSON API):
[`docs/suites-yaml.md`](suites-yaml.md). The rule's parameters are laid over the suite's and
those over the manifest's defaults, and are validated against the manifest like the suite's.
A check a rule skips for a series is not called for it.

## Not there yet

- Checks across the series of a group, and plugin checks on stateless upload runs.
- Plugin checks when a correction is re-scored: the corrected layer's score uses the
  built-in checks of the run, on both sides of the comparison.
- Threshold suggestions for plugin checks.
- Checks written in SQL (ADR-0009). A suite's YAML form parameterises checks and defines
  none; see below.
