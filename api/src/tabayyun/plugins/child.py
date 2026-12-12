"""The plugin child process (spec 046): `python -I -c "... from tabayyun.plugins.child import
main; main()"`, started by `tabayyun.plugins.host` with an empty environment, its own session
and the plugin's directory as working directory.

Protocol, on the descriptors the parent gave as stdin and stdout; every frame is an 8-byte
big-endian length followed by that many bytes:

1. parent: JSON `{"plugin_dir", "limits": {"memory_mb", "cpu_s"}, "mode"}`;
2. child: JSON `{"ready": true, "layers", "landlock_abi", "errors", "readable"}` once the
   sandbox is up, or `{"error": "sandbox unavailable: <layer>", ...}` and it exits;
3. per check and series, parent: JSON `{"entry", "params", "context"}`, then the samples as
   one frame holding an Arrow IPC stream; child: JSON `{"findings": [...]}` or `{"error"}`.

The sandbox goes up after PyArrow is imported and before any plugin code is: the import
needs files the sandbox no longer lets the process open.

Standard library and PyArrow only; nothing of the API is imported here.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import struct
import sys
from typing import Any, BinaryIO

from tabayyun.plugins import sandbox

HEADER = struct.Struct("!Q")
EXIT_SANDBOX = 3
EXIT_PROTOCOL = 4
MAX_ERROR = 300
# Entry modules live in `sys.modules` under this prefix, apart from what Python imports.
PRIVATE_PREFIX = "_tabayyun_plugin_"


def read_frame(stream: BinaryIO) -> bytes | None:
    """One frame's payload; None at a clean end of the stream."""
    header = stream.read(HEADER.size)
    if not header:
        return None
    if len(header) < HEADER.size:
        raise EOFError("stream ended inside a frame header")
    (length,) = HEADER.unpack(header)
    payload = stream.read(length)
    if len(payload) < length:
        raise EOFError("stream ended inside a frame")
    return payload


def write_frame(stream: BinaryIO, payload: bytes) -> None:
    """Write one frame and flush it."""
    stream.write(HEADER.pack(len(payload)))
    stream.write(payload)
    stream.flush()


def error_text(exc: BaseException) -> str:
    """`<Type>: <first line>` of an exception, at most 300 characters."""
    name = type(exc).__name__
    try:
        lines = str(exc).strip().splitlines()
    # The exception is the plugin's, and so is its `__str__`: whatever that raises, the check
    # is reported by the type's name and the child stays up.
    except Exception:  # noqa: BLE001
        lines = []
    return (f"{name}: {lines[0]}" if lines else name)[:MAX_ERROR]


def _private_streams() -> tuple[BinaryIO, BinaryIO]:
    """Move the protocol off descriptors 0 and 1, so that plugin code that prints or reads
    its standard input cannot corrupt a frame: 0 becomes `/dev/null`, 1 becomes stderr."""
    rx = os.fdopen(os.dup(0), "rb")
    tx = os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null, 0)
    finally:
        os.close(null)
    os.dup2(2, 1)
    return rx, tx


def load_entry(plugin_dir: str, entry: str) -> Any:
    """The function a manifest's `module:function` names, from `<plugin_dir>/<module>.py`.

    The file is loaded under a name of its own and kept in `sys.modules` under it, so that
    a plugin file called like a module this process already imported (`json.py`) is the one
    that runs, and so that it is executed once per child.
    """
    module_name, _, function_name = entry.partition(":")
    private = f"{PRIVATE_PREFIX}{module_name}"
    module = sys.modules.get(private)
    if module is None:
        path = os.path.join(plugin_dir, f"{module_name}.py")
        spec = importlib.util.spec_from_file_location(private, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {module_name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[private] = module
        loaded = False
        try:
            spec.loader.exec_module(module)
            loaded = True
        finally:
            if not loaded:
                # Not half a module for the next series: it is loaded again, and fails again.
                del sys.modules[private]
    try:
        return getattr(module, function_name)
    except AttributeError:
        raise AttributeError(f"{module_name}.py has no function `{function_name}`") from None


def _run_check(pa: Any, plugin_dir: str, request: dict[str, Any], samples: bytes) -> list[Any]:
    """Load the entry function (once per module) and call it on the samples."""
    function = load_entry(plugin_dir, str(request["entry"]))
    table = pa.ipc.open_stream(samples).read_all()
    findings = function(table, request["params"], request["context"])
    if not isinstance(findings, list):
        raise TypeError(f"the check returned {type(findings).__name__}, not a list of findings")
    return findings


def serve(rx: BinaryIO, tx: BinaryIO) -> int:
    """The child's life after the streams are private: sandbox, then requests until the
    parent closes the stream. Returns the exit code."""
    hello = read_frame(rx)
    if hello is None:
        return EXIT_PROTOCOL
    config = json.loads(hello)
    plugin_dir = str(config["plugin_dir"])
    mode: sandbox.Mode = "relaxed" if config.get("mode") == "relaxed" else "required"
    limits = sandbox.Limits(
        memory_mb=int(config["limits"]["memory_mb"]), cpu_s=int(config["limits"]["cpu_s"])
    )

    # Before the sandbox: these imports open shared libraries and read `/proc` and `/sys`.
    # `compute` is loaded now so that plugins can use it; the samples arrive through `ipc`.
    pa = importlib.import_module("pyarrow")
    for submodule in ("pyarrow.compute", "pyarrow.ipc"):
        importlib.import_module(submodule)

    report = sandbox.apply(limits, plugin_dir, mode)
    if mode == "required" and not report.complete:
        answer = {"error": f"sandbox unavailable: {report.first_missing}", **report.to_json()}
        write_frame(tx, json.dumps(answer).encode())
        return EXIT_SANDBOX
    write_frame(tx, json.dumps({"ready": True, **report.to_json()}).encode())

    sys.path.insert(0, plugin_dir)
    while True:
        header = read_frame(rx)
        if header is None:
            return 0
        samples = read_frame(rx)
        if samples is None:
            return EXIT_PROTOCOL
        request = json.loads(header)
        try:
            reply = json.dumps({"findings": _run_check(pa, plugin_dir, request, samples)}, allow_nan=False)
        # The one place that must take whatever plugin code raises, at import or in the call,
        # and whatever its result does to the JSON encoder: the error goes back as a frame
        # and the child stays up for the next series. SystemExit and KeyboardInterrupt end it.
        except Exception as exc:  # noqa: BLE001
            reply = json.dumps({"error": error_text(exc)})
        del samples
        write_frame(tx, reply.encode())


def main() -> None:
    """Entry point: the probe when asked for it, else the protocol loop."""
    if sys.argv[1:] == [sandbox.PROBE_ARG]:
        sys.stdout.write(json.dumps(sandbox.self_test()))
        sys.stdout.flush()
        return
    sandbox.die_with_parent()
    rx, tx = _private_streams()
    try:
        code = serve(rx, tx)
    except (EOFError, BrokenPipeError):  # the parent went away mid-frame
        code = EXIT_PROTOCOL
    sys.stdout.flush()
    # Not sys.exit: interpreter shutdown would run plugin-registered handlers and wait for
    # plugin threads, after the parent has stopped listening.
    os._exit(code)


if __name__ == "__main__":
    main()
