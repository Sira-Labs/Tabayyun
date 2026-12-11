"""The plugin sandbox (ADR-0025): what an unprivileged process may do to itself.

Three layers, applied by the child in this order after it imported what it needs and before
it loads plugin code:

1. `setrlimit`: address space, CPU seconds, no file writes, no core dump;
2. Landlock: an allow-list of readable paths and no writable one; with ABI 4 no TCP bind or
   connect, with ABI 6 no signals or abstract sockets out of the domain;
3. seccomp with `no_new_privs`: a deny-list answered with `EPERM`. It also denies `truncate`
   and `ftruncate`, which Landlock covers only from ABI 3: on ABI 1 and 2 the two layers
   together forbid every change to a file, and Landlock without seccomp is reported as
   not active.

`probe()` is the parent's side: it starts a short-lived child that applies the layers to
itself and reports which ones the host supports.

Standard library only: the child imports this module before the sandbox is up.
"""

from __future__ import annotations

import ctypes
import errno
import importlib.util
import json
import os
import platform
import resource
import signal
import struct
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Literal

Mode = Literal["required", "relaxed"]
LAYERS = ("rlimits", "landlock", "seccomp")
PROBE_ARG = "probe"
PROBE_TIMEOUT_S = 20.0


class SandboxError(Exception):
    """A layer that could not be applied; the message starts with the layer's name."""

    def __init__(self, layer: str, reason: str) -> None:
        super().__init__(f"{layer}: {reason}")
        self.layer = layer
        self.reason = reason


@dataclass(frozen=True)
class Limits:
    """Resource limits of one child process."""

    memory_mb: int
    cpu_s: int


# --- system calls -----------------------------------------------------------------------

PR_SET_PDEATHSIG = 1
PR_SET_SECCOMP = 22
PR_SET_NO_NEW_PRIVS = 38
SECCOMP_MODE_FILTER = 2
SECCOMP_SET_MODE_FILTER = 1
SECCOMP_FILTER_FLAG_TSYNC = 1

# Landlock's numbers are the same on every architecture.
SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_PATH_BENEATH = 1

FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
# Bits 0 to 12 exist since ABI 1: execute, write, read, list, remove and the seven "make".
FS_ABI1 = (1 << 13) - 1
FS_REFER = 1 << 13  # ABI 2
FS_TRUNCATE = 1 << 14  # ABI 3
TRUNCATE_ABI = 3
FS_IOCTL_DEV = 1 << 15  # ABI 5
NET_BIND_TCP = 1 << 0  # ABI 4
NET_CONNECT_TCP = 1 << 1
SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0  # ABI 6
SCOPE_SIGNAL = 1 << 1

# Threads that exist before Landlock keep running outside its domain (the kernel restricts
# the calling thread and what it starts). Only threads known to open no files are accepted:
# jemalloc's purge thread, which Arrow's allocator starts when the library loads.
HARMLESS_THREADS = frozenset({"jemalloc_bg_thd"})

# Never on the allow-list, whatever the installation looks like: a Python found directly
# under one of these would open the directory as a whole.
NEVER_READABLE = frozenset(
    {
        "/",
        "/proc",
        "/sys",
        "/dev",
        "/etc",
        "/tmp",  # noqa: S108  (a path that is refused, not a temporary file that is used)
        "/var",
        "/run",
        "/home",
        "/root",
    }
)
# A Python installed under one of these gets its `lib/pythonX.Y` only, not the whole prefix.
SHARED_PREFIXES = frozenset({"/usr", "/usr/local", "/opt"})


# The system calls below are Linux's; elsewhere (a developer's macOS) Landlock and seccomp
# report themselves as missing and `relaxed` runs with the resource limits alone.
_LINUX = sys.platform.startswith("linux")


@lru_cache(maxsize=1)
def _libc() -> ctypes.CDLL:
    return ctypes.CDLL(None, use_errno=True)


def _syscall(number: int, *args: Any) -> int:
    """Call a raw system call; raises OSError with the kernel's errno on failure."""
    libc = _libc()
    libc.syscall.restype = ctypes.c_long
    result = int(libc.syscall(ctypes.c_long(number), *args))
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def _no_new_privs() -> None:
    libc = _libc()
    if libc.prctl(
        PR_SET_NO_NEW_PRIVS, ctypes.c_ulong(1), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def die_with_parent() -> None:
    """Have the kernel kill this process when the thread that started it ends, so that a
    worker that is killed in the middle of a run leaves no plugin behind. The host starts
    and ends a child inside one call on one thread, so that thread outlives the child
    whenever the worker does. Best effort: a kernel that refuses changes nothing else."""
    if not _LINUX:
        return
    _libc().prctl(
        PR_SET_PDEATHSIG,
        ctypes.c_ulong(signal.SIGKILL),
        ctypes.c_ulong(0),
        ctypes.c_ulong(0),
        ctypes.c_ulong(0),
    )


# --- resource limits --------------------------------------------------------------------


def apply_rlimits(limits: Limits) -> None:
    """Limit address space and CPU seconds, forbid file writes and core dumps.

    Raises:
        SandboxError: a limit the kernel refused.
    """
    wanted = (
        (resource.RLIMIT_AS, limits.memory_mb * 1024 * 1024, limits.memory_mb * 1024 * 1024),
        # The soft limit ends the process with SIGXCPU; the hard one, a second later, with SIGKILL.
        (resource.RLIMIT_CPU, limits.cpu_s, limits.cpu_s + 1),
        (resource.RLIMIT_FSIZE, 0, 0),
        (resource.RLIMIT_CORE, 0, 0),
    )
    for which, soft, hard in wanted:
        _, ceiling = resource.getrlimit(which)
        if ceiling != resource.RLIM_INFINITY:
            # An ordinary user cannot raise a hard limit; a lower one already in force stays.
            soft, hard = min(soft, ceiling), min(hard, ceiling)
        try:
            resource.setrlimit(which, (soft, hard))
        except (ValueError, OSError) as exc:
            raise SandboxError("rlimits", str(exc)) from exc


# --- Landlock ---------------------------------------------------------------------------


def landlock_abi() -> int:
    """The kernel's Landlock ABI version; 0 when Landlock is absent or switched off."""
    if not _LINUX:
        return 0
    try:
        return _syscall(
            SYS_LANDLOCK_CREATE_RULESET,
            ctypes.c_void_p(None),
            ctypes.c_size_t(0),
            ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
        )
    except OSError:
        return 0


def _loaded_library_dirs() -> set[str]:
    """Directories of the shared libraries this process has mapped: their siblings are what
    a lazy import loads next (PyArrow's compute and dataset libraries)."""
    dirs: set[str] = set()
    try:
        with open("/proc/self/maps", encoding="utf-8", errors="replace") as maps:
            for line in maps:
                path = line.rstrip("\n").partition("/")[2]
                if path and (path.endswith(".so") or ".so." in path):
                    dirs.add(os.path.dirname(os.path.realpath("/" + path)))
    except OSError:
        return dirs
    return dirs


def readable_paths(plugin_dir: str | None) -> list[str]:
    """The Landlock allow-list: the Python installation, the directories of `sys.path`, the
    directories of the loaded shared libraries, and the plugin's own directory. Call it
    before restricting: it reads `/proc/self/maps`.

    Raises:
        SandboxError: the installation would put a system directory (`/etc`, `/tmp`, `/proc`,
            a home directory as a whole, ...) on the list.
    """
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    paths: set[str] = set()
    for prefix in {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}:
        real = os.path.realpath(prefix)
        if real in SHARED_PREFIXES or real == "/":
            root = "" if real == "/" else real
            paths.update(f"{root}/{lib}/{version}" for lib in ("lib", "lib64"))
        else:
            paths.add(real)
    paths.update(os.path.realpath(p) for p in sys.path if p and os.path.isabs(p))
    paths.update(_loaded_library_dirs())
    if plugin_dir is not None:
        paths.add(os.path.realpath(plugin_dir))
    existing = sorted(p for p in paths if os.path.exists(p))
    refused = [p for p in existing if p in NEVER_READABLE]
    if refused:
        raise SandboxError("landlock", f"refusing to make {refused[0]} readable")
    return existing


def _other_threads() -> list[str]:
    """Names of this process's threads other than the calling one."""
    own = str(_gettid())
    names = []
    for tid in os.listdir("/proc/self/task"):
        if tid == own:
            continue
        try:
            with open(f"/proc/self/task/{tid}/comm", encoding="utf-8", errors="replace") as comm:
                names.append(comm.read().strip())
        except OSError:  # the thread ended meanwhile
            continue
    return names


def _gettid() -> int:
    return int(getattr(os, "gettid", os.getpid)())


def apply_landlock(read_paths: Sequence[str]) -> int:
    """Restrict this thread, and every thread and process it starts, to reading `read_paths`
    (files and whole directories) and writing nothing; returns the ABI version used.

    Raises:
        SandboxError: no Landlock, a thread that would stay outside the domain, or a call
            the kernel refused.
    """
    abi = landlock_abi()
    if abi < 1:
        raise SandboxError("landlock", "not supported by this kernel")
    try:
        strangers = sorted(set(_other_threads()) - HARMLESS_THREADS)
    except OSError as exc:
        raise SandboxError("landlock", f"cannot list the threads: {exc.strerror}") from exc
    if strangers:
        raise SandboxError("landlock", f"thread `{strangers[0]}` was started before the sandbox")
    handled_fs = FS_ABI1
    if abi >= 2:
        handled_fs |= FS_REFER
    if abi >= 3:
        handled_fs |= FS_TRUNCATE
    if abi >= 5:
        handled_fs |= FS_IOCTL_DEV
    handled_net = NET_BIND_TCP | NET_CONNECT_TCP if abi >= 4 else 0
    scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL if abi >= 6 else 0
    # struct landlock_ruleset_attr grew a field with ABI 4 and another with ABI 6; an older
    # kernel refuses a size it does not know.
    fields = [handled_fs] + ([handled_net] if abi >= 4 else []) + ([scoped] if abi >= 6 else [])
    attr = struct.pack(f"={len(fields)}Q", *fields)
    ruleset = -1
    try:
        ruleset = _syscall(
            SYS_LANDLOCK_CREATE_RULESET, ctypes.c_char_p(attr), ctypes.c_size_t(len(attr)), ctypes.c_uint32(0)
        )
        for path in read_paths:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                is_dir = os.path.isdir(path)
                allowed = FS_READ_FILE | (FS_READ_DIR if is_dir else 0)
                # struct landlock_path_beneath_attr { __u64 allowed_access; __s32 parent_fd; } packed
                rule = struct.pack("=Qi", allowed, fd)
                _syscall(
                    SYS_LANDLOCK_ADD_RULE,
                    ctypes.c_int(ruleset),
                    ctypes.c_int(LANDLOCK_RULE_PATH_BENEATH),
                    ctypes.c_char_p(rule),
                    ctypes.c_uint32(0),
                )
            finally:
                os.close(fd)
        _no_new_privs()
        _syscall(SYS_LANDLOCK_RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0))
    except OSError as exc:
        raise SandboxError("landlock", exc.strerror or str(exc)) from exc
    finally:
        if ruleset >= 0:
            os.close(ruleset)
    return abi


# --- seccomp ----------------------------------------------------------------------------

AUDIT_ARCH_X86_64 = 0xC000003E
AUDIT_ARCH_AARCH64 = 0xC00000B7
X32_SYSCALL_BIT = 0x40000000
CLONE_THREAD = 0x00010000

SECCOMP_RET_KILL_PROCESS = 0x80000000
SECCOMP_RET_ERRNO = 0x00050000
SECCOMP_RET_ALLOW = 0x7FFF0000

BPF_LD_W_ABS = 0x20
BPF_JEQ_K = 0x15
BPF_JGE_K = 0x35
BPF_JSET_K = 0x45
BPF_RET_K = 0x06

# struct seccomp_data { int nr; __u32 arch; __u64 instruction_pointer; __u64 args[6]; }
OFF_NR = 0
OFF_ARCH = 4
OFF_ARGS = 16

# System call numbers as (x86_64, aarch64), from the kernel's `asm/unistd_64.h` and
# `asm-generic/unistd.h`; None where the architecture has no such call.
_NR: dict[str, tuple[int | None, int | None]] = {
    # new sockets and everything that gives one an address or a peer
    "socket": (41, 198),
    "socketpair": (53, 199),
    "connect": (42, 203),
    "bind": (49, 200),
    "listen": (50, 201),
    "accept": (43, 202),
    "accept4": (288, 242),
    # starting a program; `clone` is filtered by its flags below
    "execve": (59, 221),
    "execveat": (322, 281),
    "fork": (57, None),
    "vfork": (58, None),
    # other processes: tracing, their memory, their file descriptors, signals by pidfd
    "ptrace": (101, 117),
    "process_vm_readv": (310, 270),
    "process_vm_writev": (311, 271),
    "pidfd_getfd": (438, 438),
    "pidfd_send_signal": (424, 424),
    "tkill": (200, 130),
    # raising limits; `prlimit64` is filtered by its arguments below
    "setrlimit": (160, 164),
    # mounts and namespaces
    "mount": (165, 40),
    "umount2": (166, 39),
    "pivot_root": (155, 41),
    "chroot": (161, 51),
    "open_tree": (428, 428),
    "move_mount": (429, 429),
    "fsopen": (430, 430),
    "fsconfig": (431, 431),
    "fsmount": (432, 432),
    "fspick": (433, 433),
    "mount_setattr": (442, 442),
    "unshare": (272, 97),
    "setns": (308, 268),
    # io_uring, bpf, kernel keyrings, and other doors into the kernel
    "io_uring_setup": (425, 425),
    "io_uring_enter": (426, 426),
    "io_uring_register": (427, 427),
    "bpf": (321, 280),
    "add_key": (248, 217),
    "request_key": (249, 218),
    "keyctl": (250, 219),
    "perf_event_open": (298, 241),
    "userfaultfd": (323, 282),
    "kexec_load": (246, 104),
    "kexec_file_load": (320, 294),
    "init_module": (175, 105),
    "finit_module": (313, 273),
    "delete_module": (176, 106),
    "open_by_handle_at": (304, 265),
    # changes to a file's mode, owner, attributes and times, which Landlock does not cover
    "chmod": (90, None),
    "fchmod": (91, 52),
    "fchmodat": (268, 53),
    "fchmodat2": (452, 452),
    "chown": (92, None),
    "fchown": (93, 55),
    "lchown": (94, None),
    "fchownat": (260, 54),
    "setxattr": (188, 5),
    "lsetxattr": (189, 6),
    "fsetxattr": (190, 7),
    "removexattr": (197, 14),
    "lremovexattr": (198, 15),
    "fremovexattr": (199, 16),
    "utime": (132, None),
    "utimes": (235, None),
    "utimensat": (280, 88),
    "futimesat": (261, None),
    # Shortening a file: Landlock has a rule for it only from ABI 3 (Linux 6.2), and the
    # file-size limit does not stop a file from shrinking. Denied on every kernel; a plugin
    # has no file it may write, so nothing it is allowed to do needs them.
    "truncate": (76, 45),
    "ftruncate": (77, 46),
}
# Calls answered by argument: (x86_64, aarch64).
_NR_CLONE = (56, 220)
_NR_CLONE3 = (435, 435)
_NR_PRLIMIT64 = (302, 261)
# Signals: allowed only to the process itself (first argument is its pid).
_NR_SIGNAL_SELF = {
    "kill": (62, 129),
    "tgkill": (234, 131),
    "rt_sigqueueinfo": (129, 138),
    "rt_tgsigqueueinfo": (297, 240),
}
_NR_SECCOMP = (317, 277)

_ARCHS = {
    "x86_64": (0, AUDIT_ARCH_X86_64),
    "amd64": (0, AUDIT_ARCH_X86_64),
    "aarch64": (1, AUDIT_ARCH_AARCH64),
    "arm64": (1, AUDIT_ARCH_AARCH64),
}


def _ins(code: int, jt: int, jf: int, k: int) -> bytes:
    """One `struct sock_filter`."""
    return struct.pack("=HBBI", code, jt, jf, k & 0xFFFFFFFF)


def seccomp_program(machine: str, pid: int) -> bytes:
    """The classic-BPF filter for `machine`: `EPERM` for the deny-list, the rest allowed.

    A call made through another architecture's entry (32-bit on x86_64) ends the process:
    its numbers would mean other calls. `clone` passes only for a new thread, `clone3`
    answers `ENOSYS` so that the C library falls back to `clone`; `prlimit64` passes only
    when it sets nothing; signals pass only to the process `pid` itself.

    Raises:
        SandboxError: no table for this architecture.
    """
    if machine not in _ARCHS:
        raise SandboxError("seccomp", f"no system call table for {machine}")
    column, audit_arch = _ARCHS[machine]
    deny = _ins(BPF_RET_K, 0, 0, SECCOMP_RET_ERRNO | errno.EPERM)
    load_nr = _ins(BPF_LD_W_ABS, 0, 0, OFF_NR)

    def arg_lo(index: int) -> bytes:
        # Little-endian on both architectures: the low half of a 64-bit argument comes first.
        return _ins(BPF_LD_W_ABS, 0, 0, OFF_ARGS + 8 * index)

    def arg_hi(index: int) -> bytes:
        return _ins(BPF_LD_W_ABS, 0, 0, OFF_ARGS + 8 * index + 4)

    program = [
        _ins(BPF_LD_W_ABS, 0, 0, OFF_ARCH),
        _ins(BPF_JEQ_K, 1, 0, audit_arch),
        _ins(BPF_RET_K, 0, 0, SECCOMP_RET_KILL_PROCESS),
        load_nr,
    ]
    if audit_arch == AUDIT_ARCH_X86_64:
        # The x32 ABI shares the architecture value and numbers its calls from this bit up.
        program += [_ins(BPF_JGE_K, 0, 1, X32_SYSCALL_BIT), deny]
    for numbers in _NR.values():
        number = numbers[column]
        if number is not None:
            program += [_ins(BPF_JEQ_K, 0, 1, number), deny]
    program += [
        _ins(BPF_JEQ_K, 0, 1, _NR_CLONE3[column]),
        _ins(BPF_RET_K, 0, 0, SECCOMP_RET_ERRNO | errno.ENOSYS),
        # clone(flags, ...): a thread of this process, or nothing.
        _ins(BPF_JEQ_K, 0, 4, _NR_CLONE[column]),
        arg_lo(0),
        _ins(BPF_JSET_K, 1, 0, CLONE_THREAD),
        deny,
        load_nr,
        # prlimit64(pid, resource, new_limit, old_limit): reading is fine, setting is not.
        _ins(BPF_JEQ_K, 0, 6, _NR_PRLIMIT64[column]),
        arg_lo(2),
        _ins(BPF_JEQ_K, 0, 2, 0),
        arg_hi(2),
        _ins(BPF_JEQ_K, 1, 0, 0),
        deny,
        load_nr,
    ]
    for numbers in _NR_SIGNAL_SELF.values():
        program += [
            _ins(BPF_JEQ_K, 0, 4, numbers[column]),
            arg_lo(0),
            _ins(BPF_JEQ_K, 1, 0, pid),
            deny,
            load_nr,
        ]
    program.append(_ins(BPF_RET_K, 0, 0, SECCOMP_RET_ALLOW))
    return b"".join(program)


class _SockFprog(ctypes.Structure):
    _fields_ = (("len", ctypes.c_ushort), ("filter", ctypes.c_void_p))


def apply_seccomp() -> None:
    """Install the deny-list on every thread of this process, with `no_new_privs`.

    Raises:
        SandboxError: no table for this architecture, or the kernel (or the host's own
            seccomp profile) refused the filter.
    """
    if not _LINUX:
        raise SandboxError("seccomp", "needs Linux")
    machine = platform.machine().lower()
    program = seccomp_program(machine, os.getpid())
    buffer = ctypes.create_string_buffer(program, len(program))
    prog = _SockFprog(len(program) // 8, ctypes.cast(buffer, ctypes.c_void_p))
    try:
        _no_new_privs()
        try:
            unsynced = _syscall(
                _NR_SECCOMP[_ARCHS[machine][0]],
                ctypes.c_uint(SECCOMP_SET_MODE_FILTER),
                ctypes.c_uint(SECCOMP_FILTER_FLAG_TSYNC),
                ctypes.byref(prog),
            )
            if unsynced:
                # With TSYNC a positive result is the id of a thread that kept its old filter;
                # then no thread got the new one.
                raise SandboxError("seccomp", f"thread {unsynced} could not take the filter")
        except OSError as exc:
            if exc.errno != errno.ENOSYS:
                raise
            # A kernel before 3.17 has only the prctl; it covers the calling thread.
            if _libc().prctl(PR_SET_SECCOMP, ctypes.c_ulong(SECCOMP_MODE_FILTER), ctypes.byref(prog)):
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code)) from exc
    except OSError as exc:
        raise SandboxError("seccomp", exc.strerror or str(exc)) from exc


# --- all layers -------------------------------------------------------------------------


@dataclass
class Report:
    """Which layers are active in a child, and why the others are not."""

    layers: dict[str, bool] = field(default_factory=lambda: dict.fromkeys(LAYERS, False))
    landlock_abi: int | None = None
    errors: dict[str, str] = field(default_factory=dict)
    readable: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Whether every layer is active."""
        return all(self.layers.values())

    @property
    def first_missing(self) -> str | None:
        """The first layer that is not active, in the order they are applied."""
        return next((layer for layer in LAYERS if not self.layers[layer]), None)

    def settle(self) -> None:
        """Take back a Landlock layer that does not keep its promise. Below ABI 3 it is the
        seccomp filter that keeps a plugin from truncating files; where that filter is not
        active (possible with `relaxed` only) "no writes" does not hold, and the layer is
        reported as missing with the reason."""
        abi = self.landlock_abi
        if self.layers["landlock"] and abi is not None and abi < TRUNCATE_ABI and not self.layers["seccomp"]:
            self.layers["landlock"] = False
            self.errors["landlock"] = f"ABI {abi} cannot forbid truncation and seccomp is not active"

    def to_json(self) -> dict[str, Any]:
        """The report as the child sends it."""
        return {
            "layers": self.layers,
            "landlock_abi": self.landlock_abi,
            "errors": self.errors,
            "readable": self.readable,
        }


def apply(limits: Limits, plugin_dir: str | None, mode: Mode) -> Report:
    """Apply the layers to this process: limits, then Landlock, then seccomp (seccomp last,
    so that it does not forbid what the first two still have to call).

    With `required` the first layer that fails stops the sequence: the caller exits without
    loading plugin code. With `relaxed` the remaining layers are still applied.
    """
    report = Report()
    steps: tuple[tuple[str, Callable[[], None]], ...] = (
        ("rlimits", lambda: apply_rlimits(limits)),
        ("landlock", lambda: _landlock_step(report, plugin_dir)),
        ("seccomp", apply_seccomp),
    )
    for layer, step in steps:
        try:
            step()
        except SandboxError as exc:
            report.errors[layer] = exc.reason
            if mode == "required":
                break
            continue
        report.layers[layer] = True
    if mode == "relaxed":
        # With `required` a missing seccomp layer has already refused the plugin, by its name.
        report.settle()
    return report


def _landlock_step(report: Report, plugin_dir: str | None) -> None:
    report.readable = readable_paths(plugin_dir)
    report.landlock_abi = apply_landlock(report.readable)


# --- the probe --------------------------------------------------------------------------


@dataclass(frozen=True)
class Capabilities:
    """What the sandbox can do on this host, as a probe child found it."""

    layers: dict[str, bool]
    landlock_abi: int | None
    errors: dict[str, str]

    @property
    def complete(self) -> bool:
        """Whether every layer could be applied."""
        return all(self.layers.get(layer, False) for layer in LAYERS)

    def usable(self, mode: Mode) -> bool:
        """Whether plugin checks run here: with every layer, or with `relaxed`."""
        return self.complete or mode == "relaxed"

    def to_json(self, mode: Mode) -> dict[str, Any]:
        """The `sandbox` object of `GET /api/plugins` and of the worker's start-up log."""
        return {
            "mode": mode,
            "layers": {layer: bool(self.layers.get(layer, False)) for layer in LAYERS},
            "landlock_abi": self.landlock_abi,
            "usable": self.usable(mode),
        }


def bootstrap(extra_paths: Iterable[str]) -> list[str]:
    """The command that starts a child: Python in isolated mode (no `PYTHON*` variables, no
    user site, no working directory on `sys.path`), with the directories this package and
    its imports come from appended to `sys.path`, running `tabayyun.plugins.child`."""
    code = (
        "import sys; sys.dont_write_bytecode = True; "
        f"sys.path.extend(p for p in {list(extra_paths)!r} if p not in sys.path); "
        "from tabayyun.plugins.child import main; main()"
    )
    return [sys.executable, "-I", "-c", code]


def package_paths(*modules: str) -> list[str]:
    """Where this package and the named top-level modules are imported from in the parent,
    without importing them: the child, in isolated mode, may not find them by itself."""
    paths = [os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))]
    for name in modules:
        spec = importlib.util.find_spec(name)
        if spec is not None and spec.origin:
            root = os.path.dirname(os.path.dirname(os.path.abspath(spec.origin)))
            if root not in paths:
                paths.append(root)
    return paths


@lru_cache(maxsize=1)
def probe() -> Capabilities:
    """Start a child that applies every layer to itself and say which ones held. Cached for
    the life of the process: a host does not grow a kernel feature while it runs."""
    none = dict.fromkeys(LAYERS, False)
    try:
        done = subprocess.run(  # noqa: S603  (our own interpreter and module, no user input)
            [*bootstrap(package_paths()), PROBE_ARG],
            env={},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=PROBE_TIMEOUT_S,
            check=False,
            start_new_session=True,
        )
        raw = json.loads(done.stdout)
        layers = {layer: raw["layers"][layer] is True for layer in LAYERS}
        abi = raw.get("landlock_abi")
        errors = {str(k): str(v) for k, v in dict(raw.get("errors") or {}).items()}
        return Capabilities(layers=layers, landlock_abi=abi if isinstance(abi, int) else None, errors=errors)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        return Capabilities(layers=none, landlock_abi=None, errors={"probe": f"{type(exc).__name__}: {exc}"})


def self_test() -> dict[str, Any]:
    """What the probe child runs: every layer on this process, with limits that would not
    get in the way, and the report of what held."""
    report = apply(Limits(memory_mb=4096, cpu_s=60), None, "relaxed")
    return report.to_json()
