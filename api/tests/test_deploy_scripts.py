"""The install, air-gap and backup scripts of spec 053, driven through a docker shim.

The shim (`DOCKER`/`ZSTD` point at it) records every call and answers from a JSON state file,
so the tests assert the exact commands the scripts issue without a docker daemon. The real
pg_dump/pg_restore path (`--direct`) is exercised by the rehearsal in
`docs/runbooks/backup-and-restore.md`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AIRGAP = ROOT / "deploy" / "airgap"
BACKUP = ROOT / "deploy" / "backup"
COMPOSE = ROOT / "deploy" / "compose.yaml"

DOCKER_SHIM = '''#!{python}
"""A docker stand-in for the deploy script tests: records calls, answers from a JSON state."""
import json
import os
import sys

STATE = os.environ["SHIM_STATE"]
LOG = os.environ["SHIM_LOG"]


def load():
    with open(STATE) as fh:
        return json.load(fh)


def save(state):
    with open(STATE, "w") as fh:
        json.dump(state, fh)


def main():
    args = sys.argv[1:]
    with open(LOG, "a") as fh:
        fh.write(json.dumps(args) + "\\n")
    state = load()
    if not args:
        return 0
    if args[0] == "pull":
        if state.get("fail_pull"):
            sys.stderr.write("Error response from daemon: manifest unknown\\n")
            return 1
        return 0
    if args[0] == "image" and len(args) > 2 and args[1] == "inspect":
        fmt = args[args.index("--format") + 1]
        ref = args[-1]
        image = state["images"].get(ref)
        if image is None:
            sys.stderr.write("Error: No such image: " + ref + "\\n")
            return 1
        if "RepoDigests" in fmt:
            repo = ref.split("@")[0].rsplit(":", 1)[0]
            print(repo + "@" + image["digest"])
        else:
            print(image["id"])
        return 0
    if args[0] == "save":
        for ref in args[1:]:
            print("archive " + ref)
        return 0
    if args[0] == "load":
        sys.stdin.read()
        return 1 if state.get("fail_load") else 0
    if args[0] == "tag":
        source, ref = args[1], args[2]
        for image in state["images"].values():
            if image["id"] == source:
                state["images"][ref] = {"id": image["id"], "digest": image["digest"]}
                save(state)
                return 0
        sys.stderr.write("Error: No such image: " + source + "\\n")
        return 1
    if args[0] != "compose":
        return 0
    rest = args[1:]
    if "-f" in rest:
        i = rest.index("-f")
        del rest[i : i + 2]
    if not rest:
        return 0
    verb = rest[0]
    if verb == "up":
        return 0
    if verb == "run":
        sys.stdin.read()
        return 1 if state.get("fail_cache") else 0
    if verb == "exec":
        cmd = rest[1:]
        if cmd and cmd[0] == "-T":
            cmd = cmd[1:]
        if cmd and cmd[0] in ("postgres", "api"):
            cmd = cmd[1:]
        if not cmd:
            return 1
        if cmd[0] == "pg_isready":
            return 0 if state.get("pg_ready", True) else 1
        if cmd[0] == "pg_dump":
            if state.get("fail_dump"):
                sys.stderr.write("pg_dump: error\\n")
                return 1
            print("PGDMP fake dump")
            return 0
        if cmd[0] == "tar":
            print("fake cache archive")
            return 0
        if cmd[0] == "psql":
            sql = cmd[-1]
            if "information_schema" in sql:
                print(state.get("tables", "0"))
            elif "alembic_version" in sql:
                print(state.get("revision", "0029"))
            return 0
        if cmd[0] == "pg_restore":
            data = sys.stdin.read()
            if "--list" in cmd:
                return 0 if data.startswith("PGDMP") else 1
            if not data.startswith("PGDMP") or state.get("fail_restore"):
                return 1
            return 0
        if cmd[0] == "tabayyun-api" and "healthcheck" in cmd:
            return 0 if state.get("healthy", True) else 1
    return 0


sys.exit(main())
'''

ZSTD_SHIM = """#!/usr/bin/env bash
if [ "${1:-}" = "-dc" ]; then exec cat "${2:?}"; fi
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out=$2; shift 2; else shift; fi
done
[ -n "$out" ] || { echo "zstd shim: no -o" >&2; exit 2; }
cat > "$out"
"""

TAG = "sha-abc123"
API = f"ghcr.io/sira-labs/tabayyun-api:{TAG}"
WEB = f"ghcr.io/sira-labs/tabayyun-web:{TAG}"
DB = re.search(r"^\s*image:\s*(timescale/timescaledb:\S+)\s*$", COMPOSE.read_text(), re.MULTILINE)
assert DB is not None
DB_IMAGE = DB.group(1)
DB_DIGEST = DB_IMAGE.split("@", 1)[1]


def image_state() -> dict[str, dict[str, str]]:
    return {
        API: {"id": "sha256:" + "1" * 64, "digest": "sha256:" + "a" * 64},
        WEB: {"id": "sha256:" + "2" * 64, "digest": "sha256:" + "b" * 64},
        DB_IMAGE: {"id": "sha256:" + "3" * 64, "digest": DB_DIGEST},
    }


class Shim:
    """The shim directory and state; `run` executes a repository script against it."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.bindir = tmp_path / "bin"
        self.bindir.mkdir()
        for name, text in (
            ("docker", DOCKER_SHIM.replace("#!{python}", "#!" + sys.executable)),
            ("zstd", ZSTD_SHIM),
        ):
            path = self.bindir / name
            path.write_text(text)
            path.chmod(0o755)
        self.state_path = tmp_path / "state.json"
        self.log_path = tmp_path / "calls.log"
        self.set_state(images=image_state())

    def set_state(self, **changes: object) -> None:
        state = {"images": image_state(), "healthy": True, "tables": "0", "revision": "0029"}
        state.update(changes)
        self.state_path.write_text(json.dumps(state))

    def state(self) -> dict[str, object]:
        return dict(json.loads(self.state_path.read_text()))

    def calls(self) -> list[list[str]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def run(
        self, script: Path, *args: str, cwd: Path | None = None, **env: str
    ) -> subprocess.CompletedProcess[str]:
        full_env = dict(os.environ)
        full_env.update(
            {
                "PATH": f"{self.bindir}:{os.environ['PATH']}",
                "SHIM_STATE": str(self.state_path),
                "SHIM_LOG": str(self.log_path),
                "DOCKER": "docker",
                "ZSTD": "zstd",
                "WAIT_S": "0",
                "POLL_S": "0",
            }
        )
        full_env.update(env)
        return subprocess.run(
            [str(script), *args], cwd=cwd or self.tmp_path, env=full_env, capture_output=True, text=True
        )


@pytest.fixture
def shim(tmp_path: Path) -> Shim:
    return Shim(tmp_path)


def bundle(shim: Shim) -> Path:
    """Build a bundle with the shim into tmp_path/bundle and return the folder."""
    out = shim.tmp_path / "bundle"
    result = shim.run(AIRGAP / "bundle.sh", "--tag", TAG, "--out", str(out))
    assert result.returncode == 0, result.stderr
    return out


# --- the air-gap bundle ------------------------------------------------------------------------


def test_bundle_writes_files_and_checksums(shim: Shim) -> None:
    out = bundle(shim)
    names = sorted(p.name for p in out.iterdir())
    assert names == [
        ".env.example",
        "SHA256SUMS",
        "compose.yaml",
        "install.sh",
        "manifest.txt",
        "tabayyun-images.tar.zst",
    ]
    lines = (out / "manifest.txt").read_text().splitlines()
    assert len(lines) == 3
    manifest = {line.split()[0]: line.split()[1:] for line in lines}
    assert manifest[API] == ["sha256:" + "a" * 64, "sha256:" + "1" * 64]
    assert manifest[WEB] == ["sha256:" + "b" * 64, "sha256:" + "2" * 64]
    assert manifest[DB_IMAGE] == [DB_DIGEST, "sha256:" + "3" * 64]
    sums = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=out, capture_output=True, text=True)
    assert sums.returncode == 0, sums.stdout + sums.stderr
    assert (out / "compose.yaml").read_bytes() == COMPOSE.read_bytes()
    assert os.access(out / "install.sh", os.X_OK)
    pulls = [c[1] for c in shim.calls() if c[0] == "pull"]
    assert pulls == [API, WEB, DB_IMAGE]
    save = [c for c in shim.calls() if c[0] == "save"]
    assert save and save[0][1:] == [API, WEB, DB_IMAGE]


def test_bundle_fails_on_pull_failure(shim: Shim) -> None:
    shim.set_state(images=image_state(), fail_pull=True)
    out = shim.tmp_path / "failed"
    result = shim.run(AIRGAP / "bundle.sh", "--tag", TAG, "--out", str(out))
    assert result.returncode == 1
    assert "pull failed" in result.stderr
    assert not (out / "tabayyun-images.tar.zst").exists()
    assert not (out / "manifest.txt").exists()


# --- install.sh ----------------------------------------------------------------------------------


def test_install_check_passes_on_an_intact_bundle(shim: Shim) -> None:
    out = bundle(shim)
    result = shim.run(out / "install.sh", "--check")
    assert result.returncode == 0, result.stderr
    assert "checksums ok" in result.stdout
    assert not [c for c in shim.calls() if c[0] in ("load", "compose")]


def test_install_check_names_a_changed_file(shim: Shim) -> None:
    out = bundle(shim)
    (out / "compose.yaml").write_text((out / "compose.yaml").read_text() + "\n# changed\n")
    result = shim.run(out / "install.sh", "--check")
    assert result.returncode == 1
    assert "checksum mismatch" in result.stderr
    assert "compose.yaml" in result.stderr


def test_install_refuses_an_image_with_another_id(shim: Shim) -> None:
    out = bundle(shim)
    images = image_state()
    images[API] = {"id": "sha256:" + "9" * 64, "digest": "sha256:" + "a" * 64}
    shim.set_state(images=images)
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 1
    assert f"image {API} has id sha256:{'9' * 64}" in result.stderr


def test_install_tags_a_reference_lost_by_load(shim: Shim) -> None:
    """docker load can lose a digest-only reference: install.sh tags it again from the id."""
    out = bundle(shim)
    images = image_state()
    del images[API]
    images[f"loaded-id@{TAG}"] = {"id": "sha256:" + "1" * 64, "digest": "sha256:" + "a" * 64}
    shim.set_state(images=images)
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 0, result.stderr
    assert "images loaded" in result.stdout
    loaded = shim.state()["images"]
    assert isinstance(loaded, dict)
    assert API in loaded


def test_install_fails_when_an_image_is_missing(shim: Shim) -> None:
    out = bundle(shim)
    images = image_state()
    del images[WEB]
    shim.set_state(images=images)
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 1
    assert f"image missing after load: {WEB}" in result.stderr


def test_install_load_only_does_not_start(shim: Shim) -> None:
    out = bundle(shim)
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 0, result.stderr
    assert "images loaded" in result.stdout
    assert not [c for c in shim.calls() if c[:1] == ["compose"] and "up" in c]


def test_install_no_start_stops_before_compose_up(shim: Shim) -> None:
    out = bundle(shim)
    result = shim.run(out / "install.sh", "--no-start")
    assert result.returncode == 0, result.stderr
    assert "not starting" in result.stdout
    assert not [c for c in shim.calls() if "up" in c]


def test_install_starts_and_waits_for_the_healthcheck(shim: Shim) -> None:
    out = bundle(shim)
    result = shim.run(out / "install.sh")
    assert result.returncode == 0, result.stderr
    assert "tabayyun is up" in result.stdout
    calls = shim.calls()
    assert ["compose", "-f", "compose.yaml", "up", "-d"] in calls
    assert ["compose", "-f", "compose.yaml", "exec", "-T", "api", "tabayyun-api", "healthcheck"] in calls


def test_install_times_out_when_the_api_never_get_healthy(shim: Shim) -> None:
    out = bundle(shim)
    shim.set_state(images=image_state(), healthy=False)
    result = shim.run(out / "install.sh")
    assert result.returncode == 1
    assert "did not become healthy" in result.stderr


# --- backup.sh -----------------------------------------------------------------------------------


def test_backup_writes_dump_cache_and_sums(shim: Shim) -> None:
    out = shim.tmp_path / "backup"
    result = shim.run(BACKUP / "backup.sh", "--out", str(out), "--file", str(COMPOSE))
    assert result.returncode == 0, result.stderr
    dumps = list(out.glob("tabayyun-*.dump"))
    caches = list(out.glob("cache-*.tar.gz"))
    assert len(dumps) == 1 and len(caches) == 1
    assert dumps[0].read_text() == "PGDMP fake dump\n"
    assert caches[0].read_text() == "fake cache archive\n"
    sums = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=out, capture_output=True, text=True)
    assert sums.returncode == 0, sums.stdout + sums.stderr
    assert sorted(p.name for p in out.glob("*")) == sorted([dumps[0].name, caches[0].name, "SHA256SUMS"])
    calls = shim.calls()
    execs = [c for c in calls if "exec" in c]
    assert any("pg_dump" in c and "-Fc" in c for c in execs)
    assert any("tar" in c and "/data/cache" in c for c in execs)
    assert result.stdout.count("sha256") == 2


def test_backup_no_cache_writes_only_the_dump(shim: Shim) -> None:
    out = shim.tmp_path / "backup"
    result = shim.run(BACKUP / "backup.sh", "--out", str(out), "--file", str(COMPOSE), "--no-cache")
    assert result.returncode == 0, result.stderr
    assert len(list(out.glob("tabayyun-*.dump"))) == 1
    assert not list(out.glob("cache-*.tar.gz"))
    assert not any("tar" in c for c in shim.calls())


def test_backup_failed_dump_leaves_no_file(shim: Shim) -> None:
    shim.set_state(images=image_state(), fail_dump=True)
    out = shim.tmp_path / "backup"
    result = shim.run(BACKUP / "backup.sh", "--out", str(out), "--file", str(COMPOSE))
    assert result.returncode == 1
    assert "pg_dump failed" in result.stderr
    assert not list(out.glob("tabayyun-*.dump"))
    assert not list(out.glob("*.tmp"))


# --- restore.sh ----------------------------------------------------------------------------------


def write_dump(path: Path, text: str = "PGDMP fake dump\n") -> Path:
    path.write_text(text)
    return path


def test_restore_refuses_a_non_empty_target(shim: Shim) -> None:
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), tables="5")
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 2
    assert "target database is not empty" in result.stderr
    restores = [c for c in shim.calls() if "pg_restore" in c and "--list" not in c]
    assert restores == []


def test_restore_force_replaces_a_non_empty_target(shim: Shim) -> None:
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), tables="5")
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE), "--force")
    assert result.returncode == 0, result.stderr
    assert "schema revision: 0029" in result.stdout
    assert any("pg_restore" in c and "--force" not in c and "--clean" in c for c in shim.calls())


def test_restore_refuses_an_unreadable_dump(shim: Shim) -> None:
    dump = write_dump(shim.tmp_path / "broken.dump", "not a dump\n")
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 1
    assert "dump is not readable" in result.stderr
    restores = [c for c in shim.calls() if "pg_restore" in c and "--list" not in c]
    assert restores == []


def test_restore_of_an_empty_target_prints_the_revision_and_starts(shim: Shim) -> None:
    dump = write_dump(shim.tmp_path / "a.dump")
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 0, result.stderr
    assert "schema revision: 0029" in result.stdout
    assert "tabayyun is up" in result.stdout
    calls = shim.calls()
    assert calls[0] == ["compose", "-f", str(COMPOSE), "up", "-d", "postgres"]
    assert ["compose", "-f", str(COMPOSE), "up", "-d"] in calls
    assert any(
        "pg_restore" in c and "--list" not in c and {"--clean", "--if-exists", "--exit-on-error"} <= set(c)
        for c in calls
    )


def test_restore_cache_archive_and_no_start(shim: Shim) -> None:
    dump = write_dump(shim.tmp_path / "a.dump")
    cache = shim.tmp_path / "cache.tar.gz"
    cache.write_text("fake cache archive\n")
    result = shim.run(
        BACKUP / "restore.sh",
        "--dump",
        str(dump),
        "--cache",
        str(cache),
        "--file",
        str(COMPOSE),
        "--no-start",
    )
    assert result.returncode == 0, result.stderr
    calls = shim.calls()
    assert not any("healthcheck" in c for c in calls)
    assert ["compose", "-f", str(COMPOSE), "up", "-d"] not in calls
    runs = [c for c in calls if "run" in c]
    assert runs and "--entrypoint" in runs[0] and "tar" in runs[0] and "-xzf" in runs[0]


def test_restore_missing_dump_is_an_error(shim: Shim) -> None:
    result = shim.run(BACKUP / "restore.sh", "--dump", str(shim.tmp_path / "missing.dump"))
    assert result.returncode == 1
    assert "dump not found" in result.stderr


def test_scripts_pass_bash_syntax_check() -> None:
    for script in sorted(list(AIRGAP.glob("*.sh")) + list(BACKUP.glob("*.sh"))):
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert result.returncode == 0, f"{script.name}: {result.stderr}"
