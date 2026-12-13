"""The parent side of the plugin host (spec 046): start the sandboxed child, speak the framed
protocol with it, and validate everything that comes back.

One `PluginSession` serves one plugin in one run. Its child is replaced when it dies or is
killed for a timeout; after three such failures the plugin's remaining work is skipped.
Nothing the child sends is trusted: an answer frame is capped at 8 MiB and every finding is
checked field by field before the core sees it.

Everything here blocks; the dataset-run executor calls `run_checks` from a thread.
"""

from __future__ import annotations

import json
import os
import signal
import struct
import subprocess
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import structlog

from tabayyun.plugins import sandbox
from tabayyun.plugins.manifest import (
    SEVERITIES,
    SEVERITY_PARAM,
    ParamError,
    Plugin,
    PluginCheck,
    merged_params,
)
from tabayyun.plugins.registry import Registry
from tabayyun.settings import Settings

log = structlog.get_logger()

HEADER = struct.Struct("!Q")
MAX_ANSWER_BYTES = 8 * 1024 * 1024
MAX_FINDINGS = 1000
MAX_SUMMARY = 500
MAX_EVIDENCE_BYTES = 16 * 1024
MAX_REASON = 300
MAX_FAILURES = 3
START_TIMEOUT_S = 30.0
SPAWN_ATTEMPTS = 2
SPAWN_RETRY_PAUSE_S = 0.2
STDERR_TAIL_BYTES = 8 * 1024
MAX_EVIDENCE_DEPTH = 32
I64_MIN, I64_MAX = -(2**63), 2**63 - 1

NOT_INSTALLED = "not installed"
STOPPED = f"plugin stopped after {MAX_FAILURES} failures"
FINDING_KEYS = frozenset({"window", "severity", "affected_fraction", "summary", "evidence"})
QUALITY_NAMES = ("good", "uncertain", "bad", "estimated")
SAMPLES_SCHEMA = pa.schema([("ts", pa.int64()), ("value", pa.float64()), ("quality", pa.string())])


@dataclass(frozen=True)
class HostConfig:
    """How plugin checks run in this process (the `TABAYYUN_PLUGIN_*` settings)."""

    mode: sandbox.Mode = "required"
    timeout_s: float = 30.0
    memory_mb: int = 2048
    cpu_s: int = 300

    @classmethod
    def from_settings(cls, settings: Settings) -> HostConfig:
        """The configuration the settings give."""
        return cls(
            mode=settings.plugin_sandbox,
            timeout_s=float(settings.plugin_timeout_s),
            memory_mb=settings.plugin_memory_mb,
            cpu_s=settings.plugin_cpu_s,
        )


@dataclass(frozen=True)
class Deps:
    """What a process needs to run plugin checks: its plugins and how to run them."""

    registry: Registry
    config: HostConfig

    @classmethod
    def from_settings(cls, settings: Settings, registry: Registry) -> Deps:
        """The registry of this process with the settings' limits."""
        return cls(registry=registry, config=HostConfig.from_settings(settings))


@dataclass(frozen=True)
class SeriesInput:
    """One series handed to plugin checks: its id, its samples and its `context.series`."""

    id: str
    table: pa.Table
    info: dict[str, Any]


@dataclass
class Outcome:
    """What the plugin checks of a run gave: valid findings in the core's `extra_findings`
    shape and `{check, reason}` entries for what did not run, both by series id."""

    findings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    skipped: dict[str, list[dict[str, str]]] = field(default_factory=dict)


class CheckFailedError(Exception):
    """One check on one series did not give findings; the message is the `skipped` reason."""


class InvalidAnswerError(CheckFailedError):
    """The child answered, but not with what the protocol allows."""


class _ChildGoneError(Exception):
    """The child died, was killed for a timeout or sent a frame that cannot be read on."""


class _SpawnError(Exception):
    """The child process could not be started at all: the host's trouble (no memory, no
    process slot, the plugin's folder gone), not something the plugin did."""


class _Exchange:
    """One request and its answer on a child: what the watchdog of that exchange may still
    act on. `done` and `expired` change under the child's lock."""

    def __init__(self) -> None:
        self.done = False
        self.expired = False


class _SandboxUnavailableError(Exception):
    """The child refused to start because a layer is missing and the mode is `required`."""


def _storable(text: str) -> bool:
    """Whether Postgres takes the text in a `jsonb` or `text` column: no NUL character and
    no half of a surrogate pair (JSON's `\\ud800` escapes give Python such strings)."""
    if "\x00" in text:
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _reason(text: str) -> str:
    """A `skipped` reason: one storable line, at most 300 characters."""
    clean = text.replace("\x00", " ").encode("utf-8", errors="replace").decode("utf-8")
    lines = clean.strip().splitlines()
    return (lines[0] if lines else "unknown error")[:MAX_REASON]


def _check_evidence(value: object, depth: int = 0) -> None:
    """Evidence must be plain JSON that the core's parser and Postgres both take: text
    without NUL, finite numbers, integers of at most 64 bits, nesting of at most 32 levels.
    Raises ValueError with what is wrong."""
    if depth > MAX_EVIDENCE_DEPTH:
        raise ValueError(f"`evidence` is nested deeper than {MAX_EVIDENCE_DEPTH} levels")
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        if not _storable(value):
            raise ValueError("`evidence` holds text that cannot be stored")
    elif isinstance(value, int):
        if not I64_MIN <= value <= I64_MAX:
            raise ValueError("`evidence` holds an integer beyond 64 bits")
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("`evidence` holds a number that is not finite")
    elif isinstance(value, list):
        for item in value:
            _check_evidence(item, depth + 1)
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not _storable(key):
                raise ValueError("`evidence` holds a key that cannot be stored")
            _check_evidence(item, depth + 1)
    else:
        raise ValueError("`evidence` holds a value that is not JSON")


def _no_constants(name: str) -> float:
    """`json.loads` hook: NaN and the infinities are not JSON and never a valid number here."""
    raise ValueError(f"{name} is not a JSON number")


def samples_table(batch: pa.RecordBatch | pa.Table) -> pa.Table:
    """A series' cached rows as plugins get them (spec 046): `ts` int64 ns since the epoch,
    `value` float64 with null for missing (a NaN becomes null), `quality` text or null,
    sorted by `ts`. Other columns (the ingest time) are left out."""
    table = pa.Table.from_batches([batch]) if isinstance(batch, pa.RecordBatch) else batch
    ts = table.column("ts").cast(pa.int64())
    value = table.column("value").cast(pa.float64())
    value = pc.if_else(pc.is_nan(value), pa.scalar(None, pa.float64()), value)
    if "quality" not in table.schema.names:
        quality = pa.nulls(table.num_rows, pa.string())
    else:
        quality = table.column("quality")
        if pa.types.is_integer(quality.type):
            # The cache stores the core's four states as codes 0 to 3.
            names = pa.array(QUALITY_NAMES, pa.string())
            in_range = pc.and_(pc.greater_equal(quality, 0), pc.less(quality, len(QUALITY_NAMES)))
            codes = pc.if_else(in_range, quality, pa.scalar(None, quality.type))
            quality = pc.take(names, codes)
        else:
            quality = quality.cast(pa.string())
    out = pa.Table.from_arrays([ts, value, quality], schema=SAMPLES_SCHEMA).combine_chunks()
    if out.num_rows > 1:
        steps = pc.pairwise_diff(out.column("ts").chunk(0))
        if not pc.all(pc.greater_equal(steps, 0), skip_nulls=True).as_py():
            out = out.sort_by("ts")
    return out


def validate_answer(
    answer: object,
    *,
    check: PluginCheck,
    params: Mapping[str, Any],
    window: tuple[int, int],
) -> list[dict[str, Any]]:
    """The findings of a child's answer as the core's `extra_findings` entries.

    One invalid finding rejects the whole answer. Windows are clipped to the run's `window`.

    Raises:
        CheckFailedError: the check raised; the message is the child's `<Type>: <first line>`.
        InvalidAnswerError: what is wrong with the answer.
    """
    if not isinstance(answer, dict):
        raise InvalidAnswerError("invalid answer: not an object")
    if set(answer) == {"error"}:
        error = answer["error"]
        if not isinstance(error, str) or not error.strip():
            raise InvalidAnswerError("invalid answer: `error` is not text")
        raise CheckFailedError(_reason(error))
    if set(answer) != {"findings"}:
        raise InvalidAnswerError("invalid answer: neither `findings` nor `error`")
    findings = answer["findings"]
    if not isinstance(findings, list):
        raise InvalidAnswerError("invalid answer: `findings` is not a list")
    if len(findings) > MAX_FINDINGS:
        raise InvalidAnswerError(f"invalid answer: more than {MAX_FINDINGS} findings")
    out = []
    for index, finding in enumerate(findings):
        try:
            out.append(_finding(finding, check=check, params=params, window=window))
        except ValueError as exc:
            raise InvalidAnswerError(_reason(f"invalid answer: finding {index}: {exc}")) from exc
    return out


def _finding(
    raw: object, *, check: PluginCheck, params: Mapping[str, Any], window: tuple[int, int]
) -> dict[str, Any]:
    """One finding, strictly typed; raises ValueError with what is wrong."""
    if not isinstance(raw, dict):
        raise ValueError("not an object")
    unknown = sorted(str(k) for k in raw if k not in FINDING_KEYS)
    if unknown:
        raise ValueError(f"unknown key `{unknown[0][:64]}`")
    span = raw.get("window")
    if not isinstance(span, dict) or set(span) != {"start", "end"}:
        raise ValueError("`window` must be {start, end}")
    start, end = span["start"], span["end"]
    for bound in (start, end):
        # A boolean is an int to Python; a window bound it is not.
        if isinstance(bound, bool) or not isinstance(bound, int) or not I64_MIN <= bound <= I64_MAX:
            raise ValueError("`window` bounds must be integers (ns since the epoch)")
    if start >= end:
        raise ValueError("`window.start` must be before `window.end`")
    start, end = max(start, window[0]), min(end, window[1])
    if start >= end:
        raise ValueError("`window` lies outside the run's window")
    fraction = raw.get("affected_fraction")
    if isinstance(fraction, bool) or not isinstance(fraction, int | float):
        raise ValueError("`affected_fraction` must be a number")
    # The comparison is false for NaN and never converts: a huge integer would overflow a float.
    if not 0 <= fraction <= 1:
        raise ValueError("`affected_fraction` must be within 0..1")
    severity = raw.get("severity", params.get(SEVERITY_PARAM))
    if severity not in SEVERITIES:
        raise ValueError(f"`severity` must be one of {', '.join(SEVERITIES)}")
    summary = raw.get("summary")
    if not isinstance(summary, str) or not 1 <= len(summary.strip()) or len(summary) > MAX_SUMMARY:
        raise ValueError(f"`summary` must be text of 1 to {MAX_SUMMARY} characters")
    if not _storable(summary):
        raise ValueError("`summary` holds text that cannot be stored")
    evidence = raw.get("evidence")
    if not isinstance(evidence, dict):
        raise ValueError("`evidence` must be an object")
    _check_evidence(evidence)
    if len(json.dumps(evidence).encode()) > MAX_EVIDENCE_BYTES:
        raise ValueError(f"`evidence` is larger than {MAX_EVIDENCE_BYTES // 1024} KiB")
    return {
        "check_id": check.full_id,
        "dimension": check.dimension,
        "severity": severity,
        "window": {"start": start, "end": end},
        "affected_fraction": float(fraction),
        "summary": summary.strip(),
        "evidence": evidence,
    }


class _Child:
    """One child process and the pipes to it."""

    def __init__(self, plugin: Plugin, config: HostConfig) -> None:
        """Start the child and wait until its sandbox is up.

        Raises:
            _SandboxUnavailableError: a layer is missing and the mode is `required`.
            _SpawnError: the process could not be started.
            _ChildGoneError: it started, then died or did not answer in time.
        """
        self.plugin = plugin
        self.report: dict[str, Any] = {}
        self._timeout_s = config.timeout_s
        # Guards the hand-over between an exchange and its watchdog, and the stderr tail.
        self._lock = threading.Lock()
        self._stderr: deque[bytes] = deque()
        self._stderr_size = 0
        try:
            self._proc = subprocess.Popen(  # noqa: S603  (our own interpreter and module; no user input)
                sandbox.bootstrap(sandbox.package_paths("pyarrow")),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={},
                cwd=plugin.path,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise _SpawnError(f"plugin process did not start ({type(exc).__name__})") from exc
        self._drain = threading.Thread(target=self._drain_stderr, name="plugin-stderr", daemon=True)
        self._drain.start()
        hello = {
            "plugin_dir": str(plugin.path),
            "limits": {"memory_mb": config.memory_mb, "cpu_s": config.cpu_s},
            "mode": config.mode,
        }
        try:
            answer = self._exchange([json.dumps(hello).encode()], START_TIMEOUT_S)
        except _ChildGoneError:
            self.close()
            raise
        try:
            report = json.loads(answer)
        except ValueError:
            report = None
        if not isinstance(report, dict) or not isinstance(report.get("layers"), dict):
            self.close()
            raise _ChildGoneError("plugin process sent no start-up report")
        self.report = report
        missing = [layer for layer in sandbox.LAYERS if report["layers"].get(layer) is not True]
        if report.get("ready") is not True or (config.mode == "required" and missing):
            self.close()
            error = report.get("error")
            fallback = f"sandbox unavailable: {missing[0] if missing else 'no report'}"
            raise _SandboxUnavailableError(_reason(error) if isinstance(error, str) else fallback)

    def _drain_stderr(self) -> None:
        """Keep the last 8 KiB of what the child (and the plugin's prints) wrote to stderr,
        so that a full pipe never blocks it."""
        stream = self._proc.stderr
        if stream is None:
            return
        try:
            while chunk := os.read(stream.fileno(), 4096):
                with self._lock:
                    self._stderr.append(chunk)
                    self._stderr_size += len(chunk)
                    while self._stderr_size > STDERR_TAIL_BYTES and len(self._stderr) > 1:
                        self._stderr_size -= len(self._stderr.popleft())
        except (OSError, ValueError):  # the pipe was closed under the reader
            return

    def stderr_tail(self) -> str:
        """The end of the child's stderr, for the log and the author's harness. Complete
        once `close` has returned: the reader has then seen the end of the pipe."""
        with self._lock:
            data = b"".join(self._stderr)
        return data.decode("utf-8", errors="replace")[-STDERR_TAIL_BYTES:]

    def _expire(self, exchange: _Exchange) -> None:
        """The watchdog of one exchange: kill the child if that exchange is still waiting.
        A timer that fires as its exchange completes finds it done and does nothing, so it
        cannot kill the child under the next exchange."""
        with self._lock:
            if exchange.done:
                return
            exchange.expired = True
            self._kill()

    def _kill(self) -> None:
        """SIGKILL to the child's process group (it leads its own session)."""
        try:
            os.killpg(self._proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            return

    def _ended(self) -> str:
        """How the child ended, as `SIGKILL` or `exit code 1`; it is reaped here."""
        try:
            code = self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._kill()
            code = self._proc.wait()
        if code < 0:
            try:
                return signal.Signals(-code).name
            except ValueError:
                return f"signal {-code}"
        return f"exit code {code}"

    def _exchange(self, frames: Sequence[bytes | memoryview], timeout_s: float) -> bytes:
        """Send the frames and read one answer frame, all within `timeout_s`.

        Raises:
            _ChildGoneError: timeout (the process group is killed), death, or an answer
                larger than the cap; the child is not usable afterwards.
        """
        stdin, stdout = self._proc.stdin, self._proc.stdout
        if stdin is None or stdout is None:
            raise _ChildGoneError("plugin process has no pipes")
        exchange = _Exchange()
        timer = threading.Timer(timeout_s, self._expire, args=(exchange,))
        timer.daemon = True
        timer.start()
        try:
            for frame in frames:
                stdin.write(HEADER.pack(len(frame)))
                stdin.write(frame)
            stdin.flush()
            header = stdout.read(HEADER.size)
            if len(header) == HEADER.size:
                (length,) = HEADER.unpack(header)
                if length > MAX_ANSWER_BYTES:
                    # Reading on would let the plugin fill this process's memory, and the
                    # stream cannot be resynchronised without reading: end the child.
                    self._kill()
                    self._proc.wait()
                    megabytes = MAX_ANSWER_BYTES // (1024 * 1024)
                    raise _ChildGoneError(f"invalid answer: larger than {megabytes} MiB")
                payload = stdout.read(length)
                if len(payload) == length:
                    with self._lock:
                        # The answer is in unless the watchdog got there first; from here
                        # on the child belongs to the next exchange.
                        if not exchange.expired:
                            exchange.done = True
                            return payload
        except (OSError, ValueError) as exc:
            # A broken or closed pipe: the child is gone; how it went is read below.
            log.debug("plugins.pipe_error", plugin=self.plugin.id, error=type(exc).__name__)
        finally:
            timer.cancel()
            with self._lock:
                exchange.done = True
        ended = self._ended()
        if exchange.expired:
            raise _ChildGoneError(f"timed out after {timeout_s:g} s")
        raise _ChildGoneError(f"plugin process ended ({ended})")

    def call(
        self, check: PluginCheck, params: Mapping[str, Any], context: Mapping[str, Any], table: pa.Table
    ) -> Any:
        """Run one check on one series' samples; returns the child's parsed answer.

        Raises:
            _ChildGoneError: as `_exchange`.
            InvalidAnswerError: the answer is not JSON.
        """
        request = json.dumps({"entry": check.entry, "params": dict(params), "context": dict(context)})
        sink = pa.BufferOutputStream()
        with pa.ipc.new_stream(sink, table.schema) as writer:
            writer.write_table(table)
        answer = self._exchange([request.encode(), memoryview(sink.getvalue())], self._timeout_s)
        try:
            return json.loads(answer, parse_constant=_no_constants)
        except (ValueError, RecursionError) as exc:
            raise InvalidAnswerError(_reason(f"invalid answer: not JSON ({exc})")) from exc

    def close(self) -> None:
        """End the child and release its pipes; safe to call twice."""
        for stream in (self._proc.stdin, self._proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:  # a flush into a pipe whose reader is gone
                    continue
        self._kill()
        self._proc.wait()
        self._drain.join(timeout=2)
        if self._proc.stderr is not None:
            self._proc.stderr.close()


class PluginSession:
    """One plugin in one run: a child that is replaced when it dies, given up after three
    dead or timed-out children. Use as a context manager, or call `close`."""

    def __init__(self, plugin: Plugin, config: HostConfig) -> None:
        self.plugin = plugin
        self.config = config
        self.failures = 0
        # The start-up report of the last child that came up (layers, ABI, readable paths).
        self.report: dict[str, Any] = {}
        self.stderr_tail = ""
        self._child: _Child | None = None
        self._unavailable: str | None = None

    def __enter__(self) -> PluginSession:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """End the child, if one is running."""
        if self._child is not None:
            # The tail is read after the close: only then has the reader drained the pipe.
            self._child.close()
            self.stderr_tail = self._child.stderr_tail()
            self._child = None

    def _failed(self, reason: str) -> CheckFailedError:
        """Count a dead or timed-out child, drop it, and build the check's failure."""
        self.failures += 1
        tail = ""
        if self._child is not None:
            self._child.close()
            tail = self._child.stderr_tail()
            self.stderr_tail = tail
            self._child = None
        log.warning(
            "plugins.child_failed",
            plugin=self.plugin.id,
            reason=reason,
            failures=self.failures,
            stderr=tail[-1000:],
        )
        return CheckFailedError(reason)

    def _ensure(self) -> _Child:
        if self._child is None:
            started = time.monotonic()
            child = _Child(self.plugin, self.config)
            self._child = child
            self.report = child.report
            log.info(
                "plugins.child_started",
                plugin=self.plugin.id,
                layers=child.report.get("layers"),
                landlock_abi=child.report.get("landlock_abi"),
                start_ms=round((time.monotonic() - started) * 1000),
            )
        return self._child

    def _started(self) -> _Child:
        """The running child, started if need be. A start the host itself could not make
        is tried `SPAWN_ATTEMPTS` times with a short pause before it is given up for this
        check; such failures are the host's and do not count against the plugin.

        Raises:
            _SpawnError: the process could not be started.
        """
        for attempt in range(1, SPAWN_ATTEMPTS + 1):
            try:
                return self._ensure()
            except _SpawnError:
                if attempt == SPAWN_ATTEMPTS:
                    raise
                time.sleep(SPAWN_RETRY_PAUSE_S)
        raise _SpawnError("plugin process did not start")  # not reached: the loop returns or raises

    def run(
        self,
        check: PluginCheck,
        params: Mapping[str, Any],
        context: Mapping[str, Any],
        table: pa.Table,
        window: tuple[int, int],
    ) -> list[dict[str, Any]]:
        """One check on one series: its valid findings as `extra_findings` entries.

        Raises:
            CheckFailedError: the `skipped` reason (spec 046, Behaviour 6).
        """
        if self._unavailable is not None:
            raise CheckFailedError(self._unavailable)
        if self.failures >= MAX_FAILURES:
            raise CheckFailedError(STOPPED)
        try:
            answer = self._started().call(check, params, context, table)
        except _SpawnError as exc:
            # Not counted among the three failures: no child ran. The next check tries again.
            log.warning("plugins.spawn_failed", plugin=self.plugin.id, reason=str(exc))
            raise CheckFailedError(str(exc)) from exc
        except _SandboxUnavailableError as exc:
            # No retry: the next child would meet the same kernel.
            self._unavailable = str(exc)
            log.warning("plugins.sandbox_unavailable", plugin=self.plugin.id, reason=str(exc))
            raise CheckFailedError(str(exc)) from exc
        except _ChildGoneError as exc:
            raise self._failed(str(exc)) from exc
        return validate_answer(answer, check=check, params=params, window=window)


def run_checks(
    deps: Deps,
    checks: Sequence[Mapping[str, Any]],
    series: Sequence[SeriesInput],
    *,
    window: tuple[int, int],
    now_ns: int,
    series_params: Mapping[str, Mapping[str, Mapping[str, Any] | None]] | None = None,
) -> Outcome:
    """Run the plugin checks `[{id, params}]` on every series; blocking, never raises for
    what a plugin does.

    One child per plugin: its checks and the series go through it one after the other. A
    check that fails on a series is listed under that series' `skipped`; the others go on.

    `series_params` holds what a suite's rules decided (spec 047), by check id and series
    id: the overrides the check gets on that series instead of its `params`, or None when
    the check does not run there. Such a series is not sent to the child for that check and
    is not listed as skipped. A check or series without an entry runs with the check's
    `params`.
    """
    outcome = Outcome()
    decided = series_params or {}

    def skip(series_id: str, check_id: str, reason: str) -> None:
        outcome.skipped.setdefault(series_id, []).append({"check": check_id, "reason": reason})

    def left_out(check_id: str, series_id: str) -> bool:
        per_series = decided.get(check_id) or {}
        return series_id in per_series and per_series[series_id] is None

    by_plugin: dict[str, list[tuple[Plugin, PluginCheck, dict[str, dict[str, Any]]]]] = {}
    for config in checks:
        check_id = str(config["id"])
        found = deps.registry.find(check_id)
        if found is None:
            for s in series:
                if not left_out(check_id, s.id):
                    skip(s.id, check_id, NOT_INSTALLED)
            continue
        plugin, check = found
        # The parameters per series; a series whose parameters the manifest here does not
        # take (it differs from the one the suite was validated against) is skipped.
        params_by_series: dict[str, dict[str, Any]] = {}
        for s in series:
            if left_out(check_id, s.id):
                continue
            overrides = (decided.get(check_id) or {}).get(s.id, config.get("params"))
            try:
                params_by_series[s.id] = dict(merged_params(check, overrides))
            except ParamError as exc:
                skip(s.id, check_id, _reason(f"invalid parameters: {exc}"))
        if params_by_series:
            by_plugin.setdefault(plugin.id, []).append((plugin, check, params_by_series))

    for jobs in by_plugin.values():
        with PluginSession(jobs[0][0], deps.config) as session:
            for _, check, params_by_series in jobs:
                for s in series:
                    params = params_by_series.get(s.id)
                    if params is None:
                        continue
                    context = {
                        "series": s.info,
                        "window": {"start": window[0], "end": window[1]},
                        "now_ns": now_ns,
                    }
                    try:
                        found_here = session.run(check, params, context, s.table, window)
                    except CheckFailedError as exc:
                        skip(s.id, check.full_id, str(exc))
                        continue
                    if found_here:
                        outcome.findings.setdefault(s.id, []).extend(found_here)
    return outcome
