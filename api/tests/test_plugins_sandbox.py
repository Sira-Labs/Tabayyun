"""The plugin sandbox and host (spec 046, ADR-0025): what a plugin is denied, the limits, the
protocol, the environment, and how each failure is recorded.

Every test writes its plugin into `tmp_path` and runs it in a real child. The tests that
need Landlock and seccomp skip on a host without them; `test_the_sandbox_is_usable_in_ci`
fails there under GitHub Actions, so that CI cannot skip them unnoticed.
"""

from __future__ import annotations

import json
import os
import platform
import struct
import subprocess
import sys
import time
from pathlib import Path

import pyarrow as pa
import pytest
from pydantic import ValidationError

from plugin_support import HOUR_NS, START_NS, WINDOW, context, load, samples, series
from tabayyun.plugins import child, host, sandbox
from tabayyun.plugins.manifest import load_manifest
from tabayyun.plugins.registry import Registry
from tabayyun.settings import Settings

FAST = host.HostConfig(timeout_s=20)

needs_sandbox = pytest.mark.skipif(
    not sandbox.probe().complete, reason=f"no complete sandbox here: {sandbox.probe().errors}"
)


def test_the_sandbox_is_usable_in_ci():
    """The denial tests below skip without Landlock or seccomp; CI must have both."""
    found = sandbox.probe()
    if not os.environ.get("GITHUB_ACTIONS"):
        if not found.complete:
            pytest.skip(f"no complete sandbox here: {found.errors}")
        return
    assert found.complete, f"the plugin sandbox is not usable on this runner: {found.errors}"
    assert found.landlock_abi is not None and found.landlock_abi >= 1


def test_probe_reports_layers_and_usability():
    found = sandbox.probe()
    assert set(found.layers) == set(sandbox.LAYERS)
    out = found.to_json("required")
    assert out["mode"] == "required" and out["usable"] == found.complete
    assert set(out["layers"]) == {"rlimits", "landlock", "seccomp"}
    assert found.to_json("relaxed")["usable"] is True
    none = sandbox.Capabilities(layers=dict.fromkeys(sandbox.LAYERS, False), landlock_abi=None, errors={})
    assert none.to_json("required") == {
        "mode": "required",
        "layers": {"rlimits": False, "landlock": False, "seccomp": False},
        "landlock_abi": None,
        "usable": False,
    }


def _run(tmp_path: Path, body: str, config: host.HostConfig = FAST, **kwargs) -> list[dict]:
    """Run one check body in the sandbox on the test samples; its validated findings."""
    plugin = load(tmp_path, "p", {"run": body}, **kwargs)
    with host.PluginSession(plugin, config) as session:
        return session.run(plugin.checks[0], dict(plugin.checks[0].defaults), context(), samples(), WINDOW)


def _fails(tmp_path: Path, body: str, config: host.HostConfig = FAST) -> str:
    with pytest.raises(host.CheckFailedError) as caught:
        _run(tmp_path, body, config)
    return str(caught.value)


# --- Behaviour 8: what the sandbox denies -------------------------------------------------

# Each body tries something and returns the errors it caught as the finding's evidence; a
# door that opened is an AssertionError, which fails the check and so the test.
DENIED = {
    "socket": """
        import socket
        caught = {}
        for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
            try:
                socket.socket(family, socket.SOCK_STREAM)
            except OSError as exc:
                caught[str(int(family))] = type(exc).__name__
            else:
                raise AssertionError("a socket was opened")
        try:
            socket.socketpair()
        except OSError as exc:
            caught["pair"] = type(exc).__name__
        else:
            raise AssertionError("a socket pair was opened")
        return [finding(context, evidence=caught)]
    """,
    "write": """
        import tempfile
        here = os.path.dirname(os.path.abspath(__file__))
        caught = {}
        for name, path in (("plugin", os.path.join(here, "x")), ("tmp", "/tmp/tabayyun-plugin-x"),
                           ("existing", os.path.join(here, "plugin.yaml"))):
            try:
                open(path, "a").close()
            except OSError as exc:
                caught[name] = type(exc).__name__
            else:
                raise AssertionError(f"{path} was opened for writing")
        for name, action in (("mkdir", lambda: os.mkdir(os.path.join(here, "d"))),
                             ("unlink", lambda: os.unlink(os.path.join(here, "plugin.yaml"))),
                             ("rename", lambda: os.rename(os.path.join(here, "plugin.yaml"),
                                                          os.path.join(here, "y"))),
                             ("chmod", lambda: os.chmod(os.path.join(here, "plugin.yaml"), 0o777)),
                             ("utime", lambda: os.utime(os.path.join(here, "plugin.yaml"))),
                             ("tempfile", lambda: tempfile.TemporaryFile())):
            try:
                action()
            except OSError as exc:
                caught[name] = type(exc).__name__
            else:
                raise AssertionError(f"{name} went through")
        return [finding(context, evidence=caught)]
    """,
    "read": """
        caught = {}
        paths = {"parent_environ": f"/proc/{os.getppid()}/environ", "own_environ": "/proc/self/environ",
                 "passwd": "/etc/passwd", "root": "/", "proc": "/proc", "tmp": "/tmp",
                 "sibling": os.path.join(os.path.dirname(os.getcwd()), "secret.txt")}
        for name, path in paths.items():
            try:
                os.listdir(path) if name in ("root", "proc", "tmp") else open(path, "rb").read()
            except OSError as exc:
                caught[name] = type(exc).__name__
            else:
                raise AssertionError(f"{path} was read")
        # Its own folder and the Python installation stay readable.
        here = os.path.dirname(os.path.abspath(__file__))
        assert "plugin.yaml" in os.listdir(here)
        assert open(os.path.join(here, "plugin.yaml")).read().startswith("id: p")
        import colorsys, decimal  # a pure module and a C extension not loaded before the sandbox
        return [finding(context, evidence=caught)]
    """,
    "program": """
        import subprocess
        caught = {}
        attempts = {"fork": os.fork, "execv": lambda: os.execv("/bin/true", ["true"]),
                    "subprocess": lambda: subprocess.run(["/bin/true"], check=False),
                    "posix_spawn": lambda: os.posix_spawn("/bin/true", ["true"], {})}
        for name, attempt in attempts.items():
            try:
                attempt()
            except OSError as exc:
                caught[name] = type(exc).__name__
            else:
                raise AssertionError(f"{name} went through")
        # `os.system` does not raise: it reports that its shell did not start.
        if os.system("exit 0") == 0:
            raise AssertionError("os.system ran a shell")
        caught["system"] = "no shell"
        return [finding(context, evidence=caught)]
    """,
    "limits": """
        import resource
        caught = {}
        before = resource.getrlimit(resource.RLIMIT_AS)  # reading a limit still works
        assert before[0] == before[1] == 2048 * 1024 * 1024, before
        assert resource.getrlimit(resource.RLIMIT_FSIZE) == (0, 0)
        assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
        assert resource.getrlimit(resource.RLIMIT_CPU) == (300, 301)
        limits = (("as", resource.RLIMIT_AS), ("cpu", resource.RLIMIT_CPU), ("fsize", resource.RLIMIT_FSIZE))
        for name, which in limits:
            try:
                resource.setrlimit(which, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
            except (OSError, ValueError) as exc:
                caught[name] = type(exc).__name__
            else:
                raise AssertionError(f"limit {name} was raised")
        try:
            unlimited = (resource.RLIM_INFINITY, resource.RLIM_INFINITY)
            resource.prlimit(os.getpid(), resource.RLIMIT_AS, unlimited)
        except (OSError, ValueError) as exc:
            caught["prlimit"] = type(exc).__name__
        else:
            raise AssertionError("prlimit raised the limit")
        assert resource.getrlimit(resource.RLIMIT_AS) == before
        return [finding(context, evidence=caught)]
    """,
    "others": """
        import ctypes, signal
        caught = {}
        try:
            os.kill(os.getppid(), 0)
        except OSError as exc:
            caught["signal_parent"] = type(exc).__name__
        else:
            raise AssertionError("a signal to the parent went through")
        os.kill(os.getpid(), 0)  # itself it may signal
        libc = ctypes.CDLL(None, use_errno=True)
        for name, call in (("ptrace", lambda: libc.ptrace(16, os.getppid(), 0, 0)),
                           ("unshare", lambda: libc.unshare(0x10000000)),
                           ("mount", lambda: libc.mount(b"none", b"/mnt", b"tmpfs", 0, 0))):
            ctypes.set_errno(0)
            if call() != -1:
                raise AssertionError(f"{name} went through")
            caught[name] = ctypes.get_errno()
        return [finding(context, evidence=caught)]
    """,
}


@needs_sandbox
@pytest.mark.parametrize("door", sorted(DENIED))
def test_sandbox_denies(tmp_path, door):
    (tmp_path / "secret.txt").write_text("not for the plugin")
    (found,) = _run(tmp_path, DENIED[door])
    caught = found["evidence"]
    expected = {
        "socket": {"2", "10", "1", "pair"},
        "write": {"plugin", "tmp", "existing", "mkdir", "unlink", "rename", "chmod", "utime", "tempfile"},
        "read": {"parent_environ", "own_environ", "passwd", "root", "proc", "tmp", "sibling"},
        "program": {"fork", "execv", "subprocess", "system", "posix_spawn"},
        "limits": {"as", "cpu", "fsize", "prlimit"},
        "others": {"signal_parent", "ptrace", "unshare", "mount"},
    }[door]
    assert set(caught) == expected, caught
    if door == "others":
        assert caught["signal_parent"] == "PermissionError"
        assert all(caught[name] == 1 for name in ("ptrace", "unshare", "mount")), caught  # EPERM
    elif door == "limits":
        assert set(caught.values()) <= {"PermissionError", "ValueError"}, caught
    elif door == "program":
        assert {v for k, v in caught.items() if k != "system"} == {"PermissionError"}, caught
    elif door == "write":
        # No directory for temporary files is usable, so the module gives up before it opens one.
        assert caught.pop("tempfile") in ("FileNotFoundError", "PermissionError")
        assert set(caught.values()) == {"PermissionError"}, caught
    else:
        assert set(caught.values()) == {"PermissionError"}, caught
    # Nothing was written next to the plugin either.
    assert sorted(p.name for p in (tmp_path / "p").iterdir() if p.name != "__pycache__") == [
        "checks.py",
        "plugin.yaml",
    ]


@needs_sandbox
def test_environment_and_descriptors_are_not_inherited(tmp_path, monkeypatch):
    monkeypatch.setenv("TABAYYUN_SESSION_SECRET", "a-secret-of-the-worker")
    monkeypatch.setenv("TABAYYUN_DATABASE_URL", "postgresql://user:password@db/tabayyun")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "nowhere"))
    secret = tmp_path / "secret.txt"
    secret.write_text("in a file the worker holds open")
    fd = os.open(secret, os.O_RDONLY)
    os.set_inheritable(fd, True)
    try:
        (found,) = _run(
            tmp_path,
            """
            import stat, sys
            kinds = {}
            for fd in range(0, 256):
                try:
                    mode = os.fstat(fd).st_mode
                except OSError:
                    continue
                kinds[fd] = "file" if stat.S_ISREG(mode) else "pipe" if stat.S_ISFIFO(mode) else "other"
            return [finding(context, evidence={
                "environ": dict(os.environ), "fds": kinds, "cwd": os.getcwd(),
                "sid": os.getsid(0) == os.getpid(),
                "isolated": bool(sys.flags.isolated), "path0": sys.path[0],
            })]
            """,
        )
    finally:
        os.close(fd)
    evidence = found["evidence"]
    # Nothing of the worker's environment; the interpreter itself may set its locale (PEP 538).
    assert set(evidence["environ"]) <= {"LC_CTYPE"}, evidence["environ"]
    # Standard streams (0 is /dev/null, 1 and 2 the stderr pipe) and the two protocol pipes.
    assert sorted(evidence["fds"].values()) == ["other", "pipe", "pipe", "pipe", "pipe"], evidence["fds"]
    assert evidence["fds"]["0"] == "other" and "file" not in evidence["fds"].values()
    assert evidence["cwd"] == str((tmp_path / "p").resolve()) == evidence["path0"]
    assert evidence["sid"] is True and evidence["isolated"] is True


@needs_sandbox
def test_the_allow_list_is_python_and_the_plugin_only(tmp_path):
    plugin = load(tmp_path, "p", {"run": "return []"})
    with host.PluginSession(plugin, FAST) as session:
        assert session.run(plugin.checks[0], {}, context(), samples(), WINDOW) == []
        report = session.report
    assert report["layers"] == {"rlimits": True, "landlock": True, "seccomp": True}
    assert report["landlock_abi"] == sandbox.probe().landlock_abi
    readable = report["readable"]
    assert str(plugin.path) in readable
    for path in (
        "/",
        "/proc",
        "/sys",
        "/dev",
        "/etc",
        "/tmp",
        "/var",
        "/home",
        "/root",
        str(tmp_path),
        os.getcwd(),
    ):
        assert path not in readable, readable
    # None of the listed directories holds what a plugin must not read.
    for secret in ("/etc/passwd", "/proc/self/environ", "/tmp/x", str(tmp_path / "secret.txt")):
        assert not any(secret.startswith(p.rstrip("/") + "/") for p in readable), (secret, readable)


def test_readable_paths_refuse_system_directories(monkeypatch):
    monkeypatch.setattr(sandbox.sys, "path", [*sys.path, "/etc"])
    with pytest.raises(sandbox.SandboxError, match="refusing to make /etc readable"):
        sandbox.readable_paths(None)


@needs_sandbox
def test_pyarrow_still_computes_and_threads_start(tmp_path):
    (found,) = _run(
        tmp_path,
        """
        import threading
        import pyarrow as pa, pyarrow.compute as pc
        mean = pc.mean(table["value"]).as_py()
        rows = range(400_000)
        big = pa.table({"k": pa.array([i % 7 for i in rows]), "v": pa.array([float(i) for i in rows])})
        grouped = big.group_by("k").aggregate([("v", "sum")]).sort_by("k")  # Acero: Arrow's thread pool
        seen = []
        workers = [threading.Thread(target=lambda: seen.append(pc.sum(big["v"]).as_py())) for _ in range(4)]
        [w.start() for w in workers]; [w.join() for w in workers]
        return [finding(context, evidence={
            "mean": mean, "rows": table.num_rows, "schema": str(table.schema), "groups": grouped.num_rows,
            "threads": len(seen), "cpus": pa.cpu_count(), "first_ts": table["ts"][0].as_py(),
            "quality": table["quality"][0].as_py(), "context": context, "params": params,
        })]
        """,
        defaults={"step": 2.5, "name": "x", "flag": True},
    )
    evidence = found["evidence"]
    assert evidence["mean"] == pytest.approx(13.0) and evidence["rows"] == 24
    assert evidence["schema"] == "ts: int64\nvalue: double\nquality: string"
    assert (evidence["groups"], evidence["threads"]) == (7, 4)
    assert (evidence["first_ts"], evidence["quality"]) == (START_NS, "good")
    assert evidence["context"] == context()
    assert evidence["params"] == {"step": 2.5, "name": "x", "flag": True}


@needs_sandbox
def test_prints_and_stdin_do_not_corrupt_the_protocol(tmp_path):
    plugin = load(
        tmp_path,
        "p",
        {
            "run": """
            import sys
            print("x" * 200_000)
            os.write(1, b"\\x00\\x00\\x00\\x00\\x00\\x00\\x00\\x02{}" * 1000)
            sys.stdout.flush()
            sys.stderr.write("to stderr\\n" * 10_000)
            assert sys.stdin.read() == ""
            return [finding(context, summary="still here")]
            """
        },
    )
    with host.PluginSession(plugin, FAST) as session:
        for _ in range(3):
            (found,) = session.run(plugin.checks[0], {}, context(), samples(), WINDOW)
            assert found["summary"] == "still here"
    assert "to stderr" in session.stderr_tail and len(session.stderr_tail) <= host.STDERR_TAIL_BYTES


# --- Behaviour 6: failures cost the check on that series and nothing else ------------------


@needs_sandbox
def test_exception_is_reported_with_type_and_first_line(tmp_path):
    assert _fails(tmp_path, "raise ValueError('boom\\nsecond line')") == "ValueError: boom"
    long = _fails(tmp_path, "raise RuntimeError('x' * 1000)")
    assert long.startswith("RuntimeError: xxx") and len(long) == 300
    assert (
        _fails(tmp_path, "return {'findings': []}")
        == "TypeError: the check returned dict, not a list of findings"
    )
    assert (
        _fails(tmp_path, "import nothing_like_this")
        == "ModuleNotFoundError: No module named 'nothing_like_this'"
    )
    assert "not JSON serializable" in _fails(tmp_path, "return [finding(context, evidence={'x': table})]")
    assert _fails(tmp_path, "return [finding(context, affected_fraction=float('nan'))]").startswith(
        "ValueError"
    )


@needs_sandbox
def test_exception_at_import_and_missing_function(tmp_path):
    folder = load(tmp_path, "p", {"run": "return []"}).path
    (folder / "checks.py").write_text("raise RuntimeError('at import')\n")
    plugin = load_manifest(folder)
    with host.PluginSession(plugin, FAST) as session, pytest.raises(host.CheckFailedError) as caught:
        session.run(plugin.checks[0], {}, context(), samples(), WINDOW)
    assert str(caught.value) == "RuntimeError: at import"
    (folder / "checks.py").write_text("other = 1\n")
    with host.PluginSession(plugin, FAST) as session, pytest.raises(host.CheckFailedError) as caught:
        session.run(plugin.checks[0], {}, context(), samples(), WINDOW)
    assert str(caught.value).startswith("AttributeError: module 'checks' has no attribute 'run'")


def _three(tmp_path: Path, bad_body: str, config: host.HostConfig) -> host.Outcome:
    """A run of two plugins on three series: `bad.run` misbehaves on series `s2` only,
    `bad.fine` and `good.run` always answer."""
    bad = f"""
        if context["series"]["id"] == "s2":
{_indent(bad_body, 12)}
        return [finding(context, summary="bad plugin, good series")]
    """
    load(tmp_path, "bad", {"run": bad, "fine": "return [finding(context, summary='fine')]"})
    load(tmp_path, "good", {"run": "return [finding(context, summary='good')]"})
    deps = host.Deps(registry=Registry.load(tmp_path), config=config)
    checks = [
        {"id": "plugin.bad.run", "params": {}},
        {"id": "plugin.bad.fine", "params": {}},
        {"id": "plugin.good.run", "params": {}},
    ]
    return host.run_checks(deps, checks, series("s1", "s2", "s3"), window=WINDOW, now_ns=WINDOW[1] - 1)


def _indent(body: str, spaces: int) -> str:
    return "\n".join(" " * spaces + line for line in body.strip().splitlines())


def _summaries(outcome: host.Outcome) -> dict[str, list[str]]:
    return {sid: sorted(f["summary"] for f in found) for sid, found in sorted(outcome.findings.items())}


EVERYTHING_ELSE = {
    "s1": ["bad plugin, good series", "fine", "good"],
    "s2": ["fine", "good"],
    "s3": ["bad plugin, good series", "fine", "good"],
}


@needs_sandbox
def test_timeout_kills_the_child_and_a_new_one_serves_the_rest(tmp_path):
    outcome = _three(tmp_path, "while True: pass", host.HostConfig(timeout_s=1.5))
    assert outcome.skipped == {"s2": [{"check": "plugin.bad.run", "reason": "timed out after 1.5 s"}]}
    assert _summaries(outcome) == EVERYTHING_ELSE


@needs_sandbox
def test_timeout_kills_a_child_that_ignores_signals_and_sleeps(tmp_path):
    body = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(600)"
    assert _fails(tmp_path, body, host.HostConfig(timeout_s=1)) == "timed out after 1 s"


@needs_sandbox
def test_memory_limit_fails_the_allocation_not_the_worker(tmp_path):
    outcome = _three(
        tmp_path, "data = bytearray(4 * 1024 ** 3)", host.HostConfig(timeout_s=20, memory_mb=1024)
    )
    assert outcome.skipped == {"s2": [{"check": "plugin.bad.run", "reason": "MemoryError"}]}
    assert _summaries(outcome) == EVERYTHING_ELSE


@needs_sandbox
def test_memory_limit_holds_for_arrow_allocations(tmp_path):
    reason = _fails(
        tmp_path,
        "import pyarrow as pa\nreturn [finding(context, evidence={'n': pa.allocate_buffer(2**32).size})]",
        host.HostConfig(timeout_s=20, memory_mb=1024),
    )
    assert reason.startswith(("ArrowMemoryError", "MemoryError", "plugin process ended")), reason


@needs_sandbox
def test_cpu_limit_ends_the_child(tmp_path):
    outcome = _three(tmp_path, "while True: pass", host.HostConfig(timeout_s=20, cpu_s=1))
    assert outcome.skipped == {
        "s2": [{"check": "plugin.bad.run", "reason": "plugin process ended (SIGXCPU)"}]
    }
    assert _summaries(outcome) == EVERYTHING_ELSE


@needs_sandbox
@pytest.mark.parametrize(
    ("body", "ended"),
    [
        ("os._exit(7)", "exit code 7"),
        ("raise SystemExit(5)", "exit code 5"),
        ("os.abort()", "SIGABRT"),
        ("import ctypes\nctypes.string_at(0)", "SIGSEGV"),
    ],
)
def test_crash_is_reported_with_signal_or_code(tmp_path, body, ended):
    outcome = _three(tmp_path, body, FAST)
    assert outcome.skipped == {
        "s2": [{"check": "plugin.bad.run", "reason": f"plugin process ended ({ended})"}]
    }
    assert _summaries(outcome) == EVERYTHING_ELSE


@needs_sandbox
def test_invalid_answer_rejects_the_check_on_that_series_only(tmp_path):
    outcome = _three(tmp_path, "return [finding(context), finding(context, severity='urgent')]", FAST)
    reason = "invalid answer: finding 1: `severity` must be one of low, medium, high, critical"
    assert outcome.skipped == {"s2": [{"check": "plugin.bad.run", "reason": reason}]}
    assert _summaries(outcome) == EVERYTHING_ELSE


@needs_sandbox
def test_answer_larger_than_the_cap_ends_the_child(tmp_path):
    outcome = _three(tmp_path, "return [finding(context, evidence={'x': 'y' * (9 * 1024 * 1024)})]", FAST)
    assert outcome.skipped == {
        "s2": [{"check": "plugin.bad.run", "reason": "invalid answer: larger than 8 MiB"}]
    }
    assert _summaries(outcome) == EVERYTHING_ELSE


@needs_sandbox
def test_three_failures_stop_the_plugin_and_not_the_others(tmp_path):
    load(tmp_path, "bad", {"run": "os._exit(1)", "later": "return [finding(context)]"})
    load(tmp_path, "good", {"run": "return [finding(context, summary='good')]"})
    deps = host.Deps(registry=Registry.load(tmp_path), config=FAST)
    checks = [{"id": f"plugin.{name}", "params": {}} for name in ("bad.run", "bad.later", "good.run")]
    ids = ["s1", "s2", "s3", "s4", "s5"]
    outcome = host.run_checks(deps, checks, series(*ids), window=WINDOW, now_ns=WINDOW[1] - 1)
    died = {"check": "plugin.bad.run", "reason": "plugin process ended (exit code 1)"}
    stopped = [
        {"check": f"plugin.bad.{c}", "reason": "plugin stopped after 3 failures"} for c in ("run", "later")
    ]
    assert outcome.skipped == {
        "s1": [died, stopped[1]],
        "s2": [died, stopped[1]],
        "s3": [died, stopped[1]],
        "s4": stopped,
        "s5": stopped,
    }
    assert _summaries(outcome) == {sid: ["good"] for sid in ids}


def test_not_installed_and_parameters_that_no_longer_fit(tmp_path):
    load(tmp_path, "here", {"run": "return []"}, defaults={"step": 1.0})
    deps = host.Deps(registry=Registry.load(tmp_path), config=FAST)
    checks = [
        {"id": "plugin.gone.run", "params": {}},
        {"id": "plugin.here.other", "params": {}},
        {"id": "plugin.here.run", "params": {"step": "wide"}},
    ]
    outcome = host.run_checks(deps, checks, series("s1"), window=WINDOW, now_ns=WINDOW[1] - 1)
    assert outcome.findings == {}
    assert outcome.skipped == {
        "s1": [
            {"check": "plugin.gone.run", "reason": "not installed"},
            {"check": "plugin.here.other", "reason": "not installed"},
            {
                "check": "plugin.here.run",
                "reason": "invalid parameters: `plugin.here.run`: `step` must be a finite number",
            },
        ]
    }


def _without_landlock(extra_paths):
    """A child that finds no Landlock, as on a kernel without it."""
    code = (
        f"import sys; sys.path.extend(p for p in {list(extra_paths)!r} if p not in sys.path); "
        "from tabayyun.plugins import sandbox; sandbox.landlock_abi = lambda: 0; "
        "from tabayyun.plugins.child import main; main()"
    )
    return [sys.executable, "-I", "-c", code]


def test_missing_layer_skips_with_required_and_runs_with_relaxed(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "bootstrap", _without_landlock)
    load(
        tmp_path,
        "p",
        {"run": "open(os.path.join(os.path.dirname(__file__), 'x'), 'w').close()\nreturn [finding(context)]"},
    )
    registry = Registry.load(tmp_path)
    checks = [{"id": "plugin.p.run", "params": {}}]
    required = host.run_checks(
        host.Deps(registry, FAST), checks, series("s1", "s2"), window=WINDOW, now_ns=WINDOW[1] - 1
    )
    skip = [{"check": "plugin.p.run", "reason": "sandbox unavailable: landlock"}]
    assert required.findings == {} and required.skipped == {"s1": skip, "s2": skip}
    assert not (tmp_path / "p" / "x").exists()  # plugin code was never loaded

    relaxed = host.HostConfig(mode="relaxed", timeout_s=20)
    plugin = registry.plugins["p"]
    with host.PluginSession(plugin, relaxed) as session:
        assert len(session.run(plugin.checks[0], {}, context(), samples(), WINDOW)) == 1
        assert session.report["layers"]["landlock"] is False
        assert session.report["errors"] == {"landlock": "not supported by this kernel"}
    assert (tmp_path / "p" / "x").exists()  # without Landlock the write went through


def test_relaxed_is_refused_in_prod(monkeypatch):
    with pytest.raises(ValidationError, match="TABAYYUN_PLUGIN_SANDBOX=relaxed is refused"):
        Settings(env="prod", plugin_sandbox="relaxed")
    monkeypatch.setenv("TABAYYUN_ENV", "prod")
    monkeypatch.setenv("TABAYYUN_PLUGIN_SANDBOX", "relaxed")
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.setenv("TABAYYUN_PLUGIN_SANDBOX", "required")
    assert Settings().plugin_sandbox == "required"
    assert Settings(env="dev", plugin_sandbox="relaxed").plugin_sandbox == "relaxed"
    with pytest.raises(ValidationError):
        Settings(plugin_sandbox="off")


def test_plugin_and_queue_settings(monkeypatch):
    for name in ("TABAYYUN_PLUGIN_DIR", "TABAYYUN_WORKER_QUEUES", "TABAYYUN_PLUGIN_SANDBOX", "TABAYYUN_ENV"):
        monkeypatch.delenv(name, raising=False)
    plain = Settings()
    assert (plain.plugin_dir, plain.plugin_sandbox, plain.worker_queues) == (None, "required", None)
    assert (plain.plugin_timeout_s, plain.plugin_memory_mb, plain.plugin_cpu_s) == (30, 2048, 300)
    # Unset: every queue, and `plugins` only with a plugin directory.
    assert plain.served_queues == ("runs", "maintenance", "mail", "fetch")
    assert Settings(plugin_dir="/plugins").served_queues == (
        "runs",
        "maintenance",
        "mail",
        "fetch",
        "plugins",
    )
    assert Settings(worker_queues=" plugins ").served_queues == ("plugins",)
    assert Settings(worker_queues="runs, mail,runs", plugin_dir="/plugins").served_queues == ("runs", "mail")
    assert Settings(plugin_dir="  ", worker_queues="").served_queues == plain.served_queues
    config = host.HostConfig.from_settings(Settings(plugin_timeout_s=5, plugin_memory_mb=512, plugin_cpu_s=9))
    assert config == host.HostConfig(mode="required", timeout_s=5.0, memory_mb=512, cpu_s=9)
    for bad in (
        {"worker_queues": "runs,nope"},
        {"worker_queues": ","},
        {"plugin_dir": "relative/plugins"},
        {"plugin_timeout_s": 0},
        {"plugin_memory_mb": 16},
        {"plugin_cpu_s": 0},
    ):
        with pytest.raises(ValidationError):
            Settings(**bad)


# --- the protocol and the answers ---------------------------------------------------------


def test_frames_round_trip(tmp_path):
    path = tmp_path / "frames"
    with path.open("wb") as out:
        child.write_frame(out, b"")
        child.write_frame(out, b"abc" * 1000)
    data = path.read_bytes()
    assert data[:8] == struct.pack("!Q", 0) and len(data) == 16 + 3000
    with path.open("rb") as stream:
        assert child.read_frame(stream) == b""
        assert child.read_frame(stream) == b"abc" * 1000
        assert child.read_frame(stream) is None
    for cut in (data[:5], data[:20]):
        path.write_bytes(cut)
        with path.open("rb") as stream, pytest.raises(EOFError):
            child.read_frame(stream)
            child.read_frame(stream)


def test_error_text_is_one_line_of_at_most_300_characters():
    assert child.error_text(ValueError("a\nb")) == "ValueError: a"
    assert child.error_text(KeyError()) == "KeyError"
    assert len(child.error_text(RuntimeError("x" * 1000))) == 300


def test_samples_are_normalised_for_plugins():
    cached = pa.record_batch(
        {
            "ts": pa.array([START_NS + 2, START_NS, START_NS + 1], pa.timestamp("ns", tz="UTC")),
            "value": pa.array([1.0, float("nan"), None], pa.float64()),
            "quality": pa.array([0, 3, 9], pa.uint8()),
            "ingest_ts": pa.array([1, 2, 3], pa.timestamp("ns", tz="UTC")),
        }
    )
    table = host.samples_table(cached)
    assert table.schema == host.SAMPLES_SCHEMA
    assert table.to_pydict() == {
        "ts": [START_NS, START_NS + 1, START_NS + 2],
        "value": [None, None, 1.0],
        "quality": ["estimated", None, "good"],
    }
    plain = host.samples_table(
        pa.table({"ts": pa.array([5, 6], pa.int64()), "value": pa.array([1, 2], pa.int32())})
    )
    assert plain.to_pydict() == {"ts": [5, 6], "value": [1.0, 2.0], "quality": [None, None]}
    text = host.samples_table(pa.table({"ts": [1], "value": [1.0], "quality": ["bad"]}))
    assert text.to_pydict()["quality"] == ["bad"]
    assert (
        host.samples_table(
            pa.table({"ts": pa.array([], pa.int64()), "value": pa.array([], pa.float64())})
        ).num_rows
        == 0
    )


def _check(tmp_path: Path, **defaults):
    return load(tmp_path, "p", {"run": "return []"}, defaults=defaults).checks[0]


def _finding(**changes) -> dict:
    base = {
        "window": {"start": WINDOW[0] + HOUR_NS, "end": WINDOW[0] + 2 * HOUR_NS},
        "severity": "high",
        "affected_fraction": 0.25,
        "summary": "a summary",
        "evidence": {"n": 1},
    }
    return {k: v for k, v in (base | changes).items() if v is not ...}


def test_valid_answer_becomes_extra_findings(tmp_path):
    check = _check(tmp_path, severity="low")
    answer = {
        "findings": [
            _finding(),
            # Clipped to the run's window; an integer fraction; the severity of the parameters.
            _finding(
                window={"start": WINDOW[0] - 5, "end": WINDOW[1] + 5}, affected_fraction=1, severity=...
            ),
        ]
    }
    first, second = host.validate_answer(answer, check=check, params={"severity": "critical"}, window=WINDOW)
    assert first == {
        "check_id": "plugin.p.run",
        "dimension": "plausibility",
        "severity": "high",
        "window": {"start": WINDOW[0] + HOUR_NS, "end": WINDOW[0] + 2 * HOUR_NS},
        "affected_fraction": 0.25,
        "summary": "a summary",
        "evidence": {"n": 1},
    }
    assert second["window"] == {"start": WINDOW[0], "end": WINDOW[1]}
    assert (second["severity"], second["affected_fraction"]) == ("critical", 1.0)
    assert host.validate_answer({"findings": []}, check=check, params={}, window=WINDOW) == []


@pytest.mark.parametrize(
    ("finding", "message"),
    [
        ("text", "not an object"),
        (_finding(extra=1), "unknown key `extra`"),
        (_finding(check_id="tby.spikes"), "unknown key `check_id`"),
        (_finding(window=...), "`window` must be {start, end}"),
        (_finding(window=[1, 2]), "`window` must be {start, end}"),
        (_finding(window={"start": 1}), "`window` must be {start, end}"),
        (_finding(window={"start": 1, "end": 2, "x": 3}), "`window` must be {start, end}"),
        (_finding(window={"start": True, "end": WINDOW[1]}), "bounds must be integers"),
        (_finding(window={"start": WINDOW[0], "end": True}), "bounds must be integers"),
        (_finding(window={"start": float(WINDOW[0]), "end": WINDOW[1]}), "bounds must be integers"),
        (_finding(window={"start": str(WINDOW[0]), "end": WINDOW[1]}), "bounds must be integers"),
        (_finding(window={"start": None, "end": WINDOW[1]}), "bounds must be integers"),
        (_finding(window={"start": WINDOW[0], "end": 2**63}), "bounds must be integers"),
        (_finding(window={"start": WINDOW[0] + 5, "end": WINDOW[0] + 5}), "must be before"),
        (_finding(window={"start": WINDOW[0] + 5, "end": WINDOW[0]}), "must be before"),
        (_finding(window={"start": WINDOW[0] - 10, "end": WINDOW[0]}), "outside the run's window"),
        (_finding(window={"start": WINDOW[1], "end": WINDOW[1] + 10}), "outside the run's window"),
        (_finding(affected_fraction=...), "`affected_fraction` must be a number"),
        (_finding(affected_fraction="0.5"), "`affected_fraction` must be a number"),
        (_finding(affected_fraction=True), "`affected_fraction` must be a number"),
        (_finding(affected_fraction=None), "`affected_fraction` must be a number"),
        (_finding(affected_fraction=float("nan")), "within 0..1"),
        (_finding(affected_fraction=float("inf")), "within 0..1"),
        (_finding(affected_fraction=-0.01), "within 0..1"),
        (_finding(affected_fraction=1.01), "within 0..1"),
        (_finding(affected_fraction=10**400), "within 0..1"),
        (_finding(severity="urgent"), "`severity` must be one of"),
        (_finding(severity=3), "`severity` must be one of"),
        (_finding(severity=None), "`severity` must be one of"),
        (_finding(severity=["low"]), "`severity` must be one of"),
        (_finding(severity=...), "`severity` must be one of"),  # and the parameters have none
        (_finding(summary=...), "`summary` must be text of 1 to 500 characters"),
        (_finding(summary=""), "`summary` must be text of 1 to 500 characters"),
        (_finding(summary="   "), "`summary` must be text of 1 to 500 characters"),
        (_finding(summary="x" * 501), "`summary` must be text of 1 to 500 characters"),
        (_finding(summary=5), "`summary` must be text of 1 to 500 characters"),
        (_finding(evidence=...), "`evidence` must be an object"),
        (_finding(evidence=[1]), "`evidence` must be an object"),
        (_finding(evidence=None), "`evidence` must be an object"),
        (_finding(evidence={"x": "y" * (16 * 1024)}), "`evidence` is larger than 16 KiB"),
        (_finding(evidence={"x": float("nan")}), "a number that is not finite"),
        (_finding(evidence={"x": [1, {"y": float("-inf")}]}), "a number that is not finite"),
        (_finding(evidence={"x": 2**64}), "an integer beyond 64 bits"),
        (_finding(evidence={"x": "a\x00b"}), "text that cannot be stored"),
        (_finding(evidence={"a\x00": 1}), "a key that cannot be stored"),
        (_finding(evidence={"x": "\ud800"}), "text that cannot be stored"),
        (_finding(evidence={"x": json.loads("[" * 40 + "]" * 40)}), "nested deeper"),
        (_finding(summary="a\x00b"), "`summary` holds text that cannot be stored"),
        (_finding(summary="\udc00"), "`summary` holds text that cannot be stored"),
    ],
)
def test_one_invalid_finding_rejects_the_answer(tmp_path, finding, message):
    check = _check(tmp_path)
    with pytest.raises(host.InvalidAnswerError) as caught:
        host.validate_answer({"findings": [_finding(), finding]}, check=check, params={}, window=WINDOW)
    assert str(caught.value).startswith("invalid answer: finding 1: ") and message in str(caught.value)
    assert len(str(caught.value)) <= 300


def test_answers_that_are_not_findings(tmp_path):
    check = _check(tmp_path)
    for answer, message in [
        ([], "not an object"),
        ("x", "not an object"),
        ({}, "neither `findings` nor `error`"),
        ({"findings": [], "error": "x"}, "neither `findings` nor `error`"),
        ({"findings": [], "more": 1}, "neither `findings` nor `error`"),
        ({"findings": {}}, "`findings` is not a list"),
        ({"findings": None}, "`findings` is not a list"),
        ({"findings": [_finding()] * 1001}, "more than 1000 findings"),
        ({"error": 5}, "`error` is not text"),
        ({"error": " "}, "`error` is not text"),
    ]:
        with pytest.raises(host.InvalidAnswerError) as caught:
            host.validate_answer(answer, check=check, params={}, window=WINDOW)
        assert message in str(caught.value), answer
    assert (
        len(host.validate_answer({"findings": [_finding()] * 1000}, check=check, params={}, window=WINDOW))
        == 1000
    )
    with pytest.raises(host.CheckFailedError) as caught:
        host.validate_answer(
            {"error": "ValueError: boom\nmore" + "x" * 500}, check=check, params={}, window=WINDOW
        )
    assert not isinstance(caught.value, host.InvalidAnswerError) and str(caught.value) == "ValueError: boom"
    with pytest.raises(host.CheckFailedError) as caught:
        host.validate_answer({"error": "bad \x00 text \ud800"}, check=check, params={}, window=WINDOW)
    assert str(caught.value) == "bad   text ?"


def test_json_constants_in_an_answer_are_refused():
    for text in ('{"findings": [{"affected_fraction": NaN}]}', '{"x": Infinity}', '{"x": -Infinity}'):
        with pytest.raises(ValueError, match="is not a JSON number"):
            json.loads(text, parse_constant=host._no_constants)


# --- the seccomp program ------------------------------------------------------------------


def _instructions(program: bytes) -> list[tuple[int, int, int, int]]:
    return [struct.unpack_from("=HBBI", program, i) for i in range(0, len(program), 8)]


@pytest.mark.parametrize(("machine", "arch"), [("x86_64", 0xC000003E), ("aarch64", 0xC00000B7)])
def test_seccomp_program_checks_the_architecture_first(machine, arch):
    program = _instructions(sandbox.seccomp_program(machine, 4242))
    assert program[0] == (sandbox.BPF_LD_W_ABS, 0, 0, 4)  # seccomp_data.arch
    assert program[1] == (sandbox.BPF_JEQ_K, 1, 0, arch)
    assert program[2] == (sandbox.BPF_RET_K, 0, 0, sandbox.SECCOMP_RET_KILL_PROCESS)
    assert program[3] == (sandbox.BPF_LD_W_ABS, 0, 0, 0)  # seccomp_data.nr
    assert program[-1] == (sandbox.BPF_RET_K, 0, 0, sandbox.SECCOMP_RET_ALLOW)
    assert len(program) < 4096
    # Every jump lands inside the program, on an instruction.
    for index, (code, jt, jf, _) in enumerate(program):
        if code in (sandbox.BPF_JEQ_K, sandbox.BPF_JGE_K, sandbox.BPF_JSET_K):
            assert index + 1 + max(jt, jf) < len(program)


def _verdict(program: list[tuple[int, int, int, int]], arch: int, nr: int, args: tuple[int, ...] = ()) -> int:
    """Interpret the filter for one system call, as the kernel would."""
    data = struct.pack("=iIQ6Q", nr, arch, 0, *(list(args) + [0] * (6 - len(args))))
    accumulator, pc = 0, 0
    while True:
        code, jt, jf, k = program[pc]
        pc += 1
        if code == sandbox.BPF_LD_W_ABS:
            (accumulator,) = struct.unpack_from("=I", data, k)
        elif code == sandbox.BPF_RET_K:
            return k
        elif code == sandbox.BPF_JEQ_K:
            pc += jt if accumulator == k else jf
        elif code == sandbox.BPF_JGE_K:
            pc += jt if accumulator >= k else jf
        elif code == sandbox.BPF_JSET_K:
            pc += jt if accumulator & k else jf
        else:
            raise AssertionError(f"unexpected instruction {code:#x}")


@pytest.mark.parametrize(
    ("machine", "arch", "nr"),
    [
        (
            "x86_64",
            0xC000003E,
            {
                "socket": 41,
                "execve": 59,
                "clone": 56,
                "clone3": 435,
                "prlimit64": 302,
                "kill": 62,
                "read": 0,
                "openat": 257,
                "mmap": 9,
                "ptrace": 101,
                "bpf": 321,
                "io_uring_setup": 425,
                "setrlimit": 160,
                "mount": 165,
                "unshare": 272,
                "keyctl": 250,
                "fork": 57,
                "tgkill": 234,
                "futex": 202,
            },
        ),
        (
            "aarch64",
            0xC00000B7,
            {
                "socket": 198,
                "execve": 221,
                "clone": 220,
                "clone3": 435,
                "prlimit64": 261,
                "kill": 129,
                "read": 63,
                "openat": 56,
                "mmap": 222,
                "ptrace": 117,
                "bpf": 280,
                "io_uring_setup": 425,
                "setrlimit": 164,
                "mount": 40,
                "unshare": 97,
                "keyctl": 219,
                "fork": None,
                "tgkill": 131,
                "futex": 98,
            },
        ),
    ],
)
def test_seccomp_program_verdicts(machine, arch, nr):
    pid = 4242
    program = _instructions(sandbox.seccomp_program(machine, pid))
    allow, eperm, enosys = (
        sandbox.SECCOMP_RET_ALLOW,
        sandbox.SECCOMP_RET_ERRNO | 1,
        sandbox.SECCOMP_RET_ERRNO | 38,
    )
    for name in ("read", "openat", "mmap", "futex"):
        assert _verdict(program, arch, nr[name]) == allow, name
    for name in (
        "socket",
        "execve",
        "ptrace",
        "bpf",
        "io_uring_setup",
        "setrlimit",
        "mount",
        "unshare",
        "keyctl",
        "fork",
    ):
        if nr[name] is not None:
            assert _verdict(program, arch, nr[name]) == eperm, name
    # Another architecture's numbers end the process, whatever the call.
    other = 0x40000003  # AUDIT_ARCH_I386
    assert _verdict(program, other, nr["read"]) == sandbox.SECCOMP_RET_KILL_PROCESS
    if machine == "x86_64":
        assert _verdict(program, arch, 0x40000000 + 59) == eperm  # execve through the x32 ABI
    # A thread may be started, a process may not; clone3 sends the C library to clone.
    thread_flags = 0x3D0F00
    assert _verdict(program, arch, nr["clone"], (thread_flags,)) == allow
    assert _verdict(program, arch, nr["clone"], (0x01200011,)) == eperm  # fork: SIGCHLD | CHILD_*
    assert _verdict(program, arch, nr["clone3"]) == enosys
    # prlimit64(pid, resource, new, old): only without a new limit, also a pointer above 4 GiB.
    assert _verdict(program, arch, nr["prlimit64"], (0, 9, 0, 0x7FFF00001000)) == allow
    assert _verdict(program, arch, nr["prlimit64"], (0, 9, 0x1000, 0)) == eperm
    assert _verdict(program, arch, nr["prlimit64"], (0, 9, 0x7FFF00000000, 0)) == eperm
    # Signals go to the process itself only.
    assert _verdict(program, arch, nr["kill"], (pid, 15)) == allow
    assert _verdict(program, arch, nr["kill"], (1, 15)) == eperm
    assert _verdict(program, arch, nr["kill"], (0, 15)) == eperm
    assert _verdict(program, arch, nr["tgkill"], (pid, pid + 1, 6)) == allow
    assert _verdict(program, arch, nr["tgkill"], (pid + 1, pid + 1, 6)) == eperm


def test_seccomp_has_no_table_for_other_architectures():
    with pytest.raises(sandbox.SandboxError, match="seccomp: no system call table for riscv64"):
        sandbox.seccomp_program("riscv64", 1)
    assert platform.machine().lower() in sandbox._ARCHS or not sandbox.probe().layers["seccomp"]


def test_syscall_table_matches_the_kernel_headers():
    """Where the kernel's headers are installed, every number in the table is checked."""
    header = Path("/usr/include/x86_64-linux-gnu/asm/unistd_64.h")
    if not header.exists():
        pytest.skip("no kernel headers for x86_64 here")
    numbers = {}
    for line in header.read_text().splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "#define" and parts[1].startswith("__NR_") and parts[2].isdigit():
            numbers[parts[1][5:]] = int(parts[2])
    table = dict(sandbox._NR) | sandbox._NR_SIGNAL_SELF
    table |= {"clone": sandbox._NR_CLONE, "clone3": sandbox._NR_CLONE3, "prlimit64": sandbox._NR_PRLIMIT64}
    table["seccomp"] = sandbox._NR_SECCOMP
    for name, (x86_64, _) in table.items():
        assert numbers.get(name) == x86_64, name
    # aarch64 uses the generic table; it has no entry for the calls its column leaves out.
    generic = Path("/usr/include/asm-generic/unistd.h")
    if not generic.exists():
        return
    numbers = {}
    for line in generic.read_text().splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "#define" and parts[2].isdigit():
            for prefix in ("__NR3264_", "__NR_"):
                if parts[1].startswith(prefix):
                    numbers.setdefault(parts[1][len(prefix) :], int(parts[2]))
    legacy = {"fork", "vfork", "chmod", "chown", "lchown", "utime", "utimes", "futimesat"}
    for name, (_, aarch64) in table.items():
        if aarch64 is None:
            assert name in legacy, name
        else:
            assert numbers.get(name) == aarch64, name


ORPHAN = """
import sys, threading, time
sys.path.insert(0, {tests!r})
from pathlib import Path
from plugin_support import WINDOW, context, load, samples
from tabayyun.plugins import host
import structlog

structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
plugin = load(Path({root!r}), "p", {{"run": "import time\\ntime.sleep(600)"}})
session = host.PluginSession(plugin, host.HostConfig(timeout_s=600))
run = lambda: session.run(plugin.checks[0], {{}}, context(), samples(), WINDOW)
threading.Thread(target=run, daemon=True).start()
while session._child is None:
    time.sleep(0.05)
print(session._child._proc.pid, flush=True)
time.sleep(600)
"""


@needs_sandbox
def test_child_does_not_outlive_a_killed_worker(tmp_path):
    """A worker that is killed in the middle of a plugin check leaves no child behind."""
    script = ORPHAN.format(tests=str(Path(__file__).parent), root=str(tmp_path))
    worker = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        child = int(worker.stdout.readline())
        assert _alive(child)
        worker.kill()
        worker.wait(timeout=10)
        deadline = time.monotonic() + 10
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _alive(child)
    finally:
        worker.kill()
        worker.stdout.close()


def _alive(pid: int) -> bool:
    """Whether the process runs (a zombie waiting to be reaped does not)."""
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False
