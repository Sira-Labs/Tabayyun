# ADR-0025: The plugin sandbox uses what an unprivileged process can do

- **Status:** Accepted
- **Date:** 2026-12-09
- **Amends:** ADR-0009 (tier 3, Python checks)

## Context

ADR-0009 decided that Python checks run in a separate worker pool "with cgroup CPU/memory
limits, no network, read-only filesystem and a seccomp profile", take a `polars.DataFrame`
and return Arrow over a pipe. Spec 046 builds it and four of those points do not hold as
written:

- The worker runs as an ordinary user in a container (`USER tabayyun`, Docker's default
  capabilities). It cannot create cgroups, and Docker's default seccomp profile refuses
  the user namespaces that an unprivileged process would need for a network or mount
  namespace.
- Polars is not a dependency of the API; PyArrow is, and the cache hands out Arrow.
- A check's findings are a few hundred bytes of text and numbers.

## Decision

1. **Isolation is built from three things a process may do to itself**, applied by the
   child after it has imported what it needs and before it loads plugin code:
   - `setrlimit`: address space, CPU seconds, no file writes (`RLIMIT_FSIZE` 0), no core
     dump;
   - **Landlock**: an allow-list of readable paths (the Python installation and the
     plugin's own directory) and no writable path; where the kernel's Landlock ABI has
     them, also no TCP bind or connect and no signals or abstract sockets out of the
     domain;
   - **seccomp** with `no_new_privs`: a deny-list (new sockets, `execve`, `ptrace` and
     reading other processes' memory, raising limits, mounts, namespaces, `io_uring`,
     `bpf`, kernel keyrings) answered with `EPERM`.
   The parent adds: an empty environment, Python's isolated mode, closed file descriptors,
   a wall-clock timeout that kills the process group.
2. **Refuse instead of run unprotected.** If a layer cannot be applied (kernel without
   Landlock, an architecture without a syscall table, a host seccomp profile that forbids
   it), plugin checks are skipped with the reason, by default
   (`TABAYYUN_PLUGIN_SANDBOX=required`). `relaxed` runs with the layers that exist and is
   refused when `TABAYYUN_ENV=prod`.
3. **cgroup limits belong to the container**, not the process: the deployment runs plugin
   checks in a worker of their own (queue `plugins`), and that service carries `mem_limit`,
   `cpus` and `pids_limit` in the compose file. The rlimits bound one check; the container
   bounds all of them.
4. **The check function takes a `pyarrow.Table`.** A plugin that wants Polars calls
   `polars.from_arrow(table)` (zero-copy) if the operator installed it.
5. **Findings come back as JSON** on the child's stdout; the samples go in as an Arrow IPC
   stream on its stdin.
6. **Plugins are installed by the operator on the filesystem** (`TABAYYUN_PLUGIN_DIR`), not
   uploaded through the API: code that runs on the server arrives the way the server's own
   code does. The API reads manifests and never imports plugin code.

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| User + network + mount namespaces (bubblewrap, nsjail) | the textbook sandbox | needs unprivileged user namespaces, which Docker's default profile and several distributions refuse; one more binary in the image | would not start in the shipped container |
| cgroup v2 delegation to the worker | real memory accounting | needs a delegated subtree: privileged setup on every install | the container's own limits do it |
| A container per check (Docker socket) | strongest of the cheap options | the worker would hold the Docker socket, which is root on the host | worse than what it protects |
| seccomp allow-list | tighter | breaks with every Python, PyArrow or glibc update | the deny-list plus Landlock closes the named doors |
| Plugins uploaded through the API | no shell access needed | an editor account becomes code execution | operator-installed only |

## Consequences

- The sandbox is as good as the kernel: Landlock needs Linux 5.13, its network rules 6.7,
  its signal scoping 6.12. Its rule against truncating a file exists from 6.2 (ABI 3);
  the seccomp layer therefore denies `truncate` and `ftruncate` on every kernel, and
  Landlock below ABI 3 without seccomp (possible with `relaxed` only) is reported as not
  active. `GET /api/plugins` and the worker's log say which layers are
  active.
- It protects the server and other tenants' data from a faulty or curious plugin; it is
  not a boundary for hostile code from the internet. The operator still chooses what to
  install. gVisor or Firecracker stay reserved for a multi-tenant service (ADR-0009).
- `RLIMIT_AS` counts address space, not resident memory, so the default (2 GiB) is higher
  than the memory a check should use.
- Plugin authors write against Arrow; `python -m tabayyun.plugins check <dir>` runs a
  plugin in the same sandbox on synthetic data.
