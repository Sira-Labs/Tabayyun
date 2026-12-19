"""The install, air-gap and backup scripts of spec 053, driven through a docker shim.

The shim (`DOCKER`/`ZSTD` point at it) records every call and answers from a JSON state file,
so the tests assert the exact commands the scripts issue without a docker daemon. The real
pg_dump/pg_restore path (`--direct`) is exercised by the rehearsal in
`docs/runbooks/backup-and-restore.md`.
"""

from __future__ import annotations

import hashlib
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
        image = state["images"].get(source)
        if image is None:
            for candidate in state["images"].values():
                if candidate["id"] == source:
                    image = candidate
                    break
        if image is not None:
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
    if verb == "config":
        # `compose config --images`: the references Compose resolves (shell env, .env and its
        # interpolation). The tests set what it answers; the default is the bundle's three.
        for ref in state.get("compose_images", []):
            print(ref)
        return 0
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
            elif "pg_available_extensions" in sql:
                if state.get("fail_timescale"):
                    sys.stderr.write("psql: error\\n")
                    return 1
                print(state.get("timescale", "0"))
            elif "alembic_version" in sql:
                print(state.get("revision", "0029"))
            return 0
        if cmd[0] == "pg_restore":
            data = sys.stdin.read()
            if "--list" in cmd:
                if not data.startswith("PGDMP"):
                    return 1
                print(state.get("toc", ""))
                return 0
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
# zstd refuses to overwrite an existing archive unless -f is passed.
if [ -e "$out" ]; then echo "zstd: $out already exists; not overwriting" >&2; exit 1; fi
cat > "$out"
"""

TAG = "sha-abc123"
API = f"ghcr.io/sira-labs/tabayyun-api:{TAG}"
WEB = f"ghcr.io/sira-labs/tabayyun-web:{TAG}"
DB = re.search(r"^\s*image:\s*(timescale/timescaledb:\S+)\s*$", COMPOSE.read_text(), re.MULTILINE)
assert DB is not None
DB_IMAGE = DB.group(1)
DB_DIGEST = DB_IMAGE.split("@", 1)[1]
# The bundle installs the database image by its tag (docker cannot tag a digest reference).
DB_REF = DB_IMAGE.split("@", 1)[0]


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
        state = {
            "images": image_state(),
            # Compose prints one image per service: web, api, worker, plugin-worker (the api
            # image again), postgres.
            "compose_images": [WEB, API, API, API, DB_REF],
            "healthy": True,
            "tables": "0",
            "revision": "0029",
        }
        state.update(changes)
        self.state_path.write_text(json.dumps(state))

    def state(self) -> dict[str, object]:
        return dict(json.loads(self.state_path.read_text()))

    def calls(self) -> list[list[str]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def run(
        self,
        script: Path,
        *args: str,
        cwd: Path | None = None,
        timeout: float = 60,
        **env: str,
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
            [str(script), *args],
            cwd=cwd or self.tmp_path,
            env=full_env,
            capture_output=True,
            text=True,
            timeout=timeout,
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
    assert manifest[DB_REF] == [DB_DIGEST, "sha256:" + "3" * 64]
    sums = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=out, capture_output=True, text=True)
    assert sums.returncode == 0, sums.stdout + sums.stderr
    expected = COMPOSE.read_text().replace(f"image: {DB_IMAGE}", f"image: {DB_REF}")
    assert (out / "compose.yaml").read_text() == expected
    assert os.access(out / "install.sh", os.X_OK)
    calls = shim.calls()
    assert [c[1] for c in calls if c[0] == "pull"] == [API, WEB, DB_IMAGE]
    assert ["tag", DB_IMAGE, DB_REF] in calls
    save = [c for c in calls if c[0] == "save"]
    assert save and save[0][1:] == [API, WEB, DB_REF]


def test_bundle_tags_mirror_references_under_the_canonical_name(shim: Shim) -> None:
    mirror = f"registry.internal:5000/sira-labs/tabayyun-api:{TAG}"
    images = image_state()
    images[mirror] = {"id": "sha256:" + "1" * 64, "digest": "sha256:" + "c" * 64}
    shim.set_state(images=images)
    out = shim.tmp_path / "bundle-mirror"
    result = shim.run(AIRGAP / "bundle.sh", "--tag", TAG, "--out", str(out), TABAYYUN_API_IMAGE=mirror)
    assert result.returncode == 0, result.stderr
    calls = shim.calls()
    assert [c[1] for c in calls if c[0] == "pull"] == [mirror, WEB, DB_IMAGE]
    assert ["tag", mirror, API] in calls
    manifest = {line.split()[0]: line.split()[1:] for line in (out / "manifest.txt").read_text().splitlines()}
    assert manifest[API][0] == "sha256:" + "c" * 64


def test_bundle_fails_on_pull_failure(shim: Shim) -> None:
    shim.set_state(images=image_state(), fail_pull=True)
    out = shim.tmp_path / "failed"
    result = shim.run(AIRGAP / "bundle.sh", "--tag", TAG, "--out", str(out))
    assert result.returncode == 1
    assert "pull failed" in result.stderr
    assert not (out / "tabayyun-images.tar.zst").exists()
    assert not (out / "manifest.txt").exists()


def test_bundle_replaces_an_existing_bundle(shim: Shim) -> None:
    """A second bundle into the same folder succeeds although zstd refuses to overwrite."""
    out = bundle(shim)
    first = (out / "manifest.txt").read_text()
    result = shim.run(AIRGAP / "bundle.sh", "--tag", TAG, "--out", str(out))
    assert result.returncode == 0, result.stderr
    assert (out / "manifest.txt").read_text() == first
    assert not list(out.glob(".bundle-stage.*"))
    assert sorted(p.name for p in out.iterdir()) == [
        ".env.example",
        "SHA256SUMS",
        "compose.yaml",
        "install.sh",
        "manifest.txt",
        "tabayyun-images.tar.zst",
    ]
    sums = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=out, capture_output=True, text=True)
    assert sums.returncode == 0, sums.stdout + sums.stderr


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


def test_install_check_rejects_a_short_checksum_file(shim: Shim) -> None:
    out = bundle(shim)
    digest = hashlib.sha256((out / "compose.yaml").read_bytes()).hexdigest()
    (out / "SHA256SUMS").write_text(f"{digest}  compose.yaml\n")
    result = shim.run(out / "install.sh", "--check")
    assert result.returncode == 1
    assert "SHA256SUMS does not list" in result.stderr
    assert "manifest.txt" in result.stderr


def test_install_check_rejects_an_unlisted_installer(shim: Shim) -> None:
    out = bundle(shim)
    lines = [
        line for line in (out / "SHA256SUMS").read_text().splitlines() if not line.endswith("  install.sh")
    ]
    (out / "SHA256SUMS").write_text("\n".join(lines) + "\n")
    result = shim.run(out / "install.sh", "--check")
    assert result.returncode == 1
    assert "SHA256SUMS does not list install.sh" in result.stderr


def test_install_check_reports_a_malformed_checksum_file(shim: Shim) -> None:
    """A malformed line fails --strict; the error must name the file, not die silently."""
    out = bundle(shim)
    (out / "SHA256SUMS").write_text((out / "SHA256SUMS").read_text() + "not a checksum line\n")
    result = shim.run(out / "install.sh", "--check")
    assert result.returncode == 1
    assert "checksum mismatch: SHA256SUMS is not well formed" in result.stderr


def test_install_refuses_a_stale_tag_in_the_env_file(shim: Shim) -> None:
    out = bundle(shim)
    (out / ".env").write_text("TABAYYUN_TAG=latest\n")
    result = shim.run(out / "install.sh")
    assert result.returncode == 1
    assert f"bundle carries {TAG}" in result.stderr
    assert not [c for c in shim.calls() if c[0] in ("load", "compose")]


def test_install_accepts_the_bundle_tag_in_the_env_file(shim: Shim) -> None:
    out = bundle(shim)
    (out / ".env").write_text(f"TABAYYUN_TAG={TAG}\n")
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 0, result.stderr
    assert "images loaded" in result.stdout


def test_install_accepts_compose_dotenv_quotes_and_comments(shim: Shim) -> None:
    """Compose's dotenv syntax: a trailing ` # comment` and surrounding quotes are not the tag."""
    for value in (f"{TAG} # installed release", f'"{TAG}" # installed', f"'{TAG}'"):
        out = bundle(shim)
        (out / ".env").write_text(f"TABAYYUN_TAG={value}\n")
        result = shim.run(out / "install.sh", "--load-only")
        assert result.returncode == 0, f"{value!r}: {result.stderr}"
        assert "images loaded" in result.stdout


def test_install_still_refuses_a_different_tag_with_a_comment(shim: Shim) -> None:
    out = bundle(shim)
    (out / ".env").write_text("TABAYYUN_TAG=latest # installed release\n")
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 1
    assert "TABAYYUN_TAG=latest" in result.stderr


def test_install_refuses_images_compose_resolves_beyond_the_bundle(shim: Shim) -> None:
    """An exported TABAYYUN_TAG wins over .env in Compose: what Compose resolves is what counts.

    The text check of `.env` passes (it names the bundle's tag), but `compose config --images`
    answers with `latest` references — the images the shell would start. install.sh refuses
    before loading anything and before `up -d`.
    """
    out = bundle(shim)
    (out / ".env").write_text(f"TABAYYUN_TAG={TAG}\n")
    shim.set_state(
        images=image_state(),
        compose_images=[
            "ghcr.io/sira-labs/tabayyun-web:latest",
            "ghcr.io/sira-labs/tabayyun-api:latest",
            DB_REF,
        ],
    )
    result = shim.run(out / "install.sh", TABAYYUN_TAG="latest")
    assert result.returncode == 1
    assert "compose resolves images other than the bundle's" in result.stderr
    assert f"the bundle carries: {API} {WEB} {DB_REF}" in result.stderr
    calls = shim.calls()
    assert not [c for c in calls if c[0] == "load"]
    assert not [c for c in calls if c[:2] == ["compose", "-f"] and "up" in c]


def test_install_accepts_repeated_references_of_the_same_bundle_image(shim: Shim) -> None:
    """Compose prints one image per service, so the api image appears for api, worker and
    plugin-worker: repeats of a bundled reference are the bundle's (the default shim state)."""
    out = bundle(shim)
    (out / ".env").write_text(f"TABAYYUN_TAG={TAG}\n")
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 0, result.stderr
    assert "images loaded" in result.stdout


def test_install_accepts_an_interpolated_tag_that_compose_resolves_to_the_bundle(
    shim: Shim,
) -> None:
    """`.env` may say TABAYYUN_TAG=${RELEASE_TAG}: Compose interpolates it, so the text check
    skips it and the images Compose resolves are compared with the manifest instead."""
    out = bundle(shim)
    (out / ".env").write_text("TABAYYUN_TAG=${RELEASE_TAG}\n")
    result = shim.run(out / "install.sh", "--load-only", RELEASE_TAG=TAG)
    assert result.returncode == 0, result.stderr
    assert "images loaded" in result.stdout
    assert ["compose", "-f", "compose.yaml", "config", "--images"] in shim.calls()


def test_install_refuses_another_image_reference_in_the_env_file(shim: Shim) -> None:
    """compose prefers TABAYYUN_API_IMAGE over the tag: a foreign reference is refused early."""
    out = bundle(shim)
    other = f"ghcr.io/sira-labs/tabayyun-api@sha256:{'f' * 64}"
    (out / ".env").write_text(f"TABAYYUN_API_IMAGE={other}\n")
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 1
    assert f"TABAYYUN_API_IMAGE={other}" in result.stderr
    assert f"bundle carries {API}" in result.stderr
    assert not [c for c in shim.calls() if c[0] in ("load", "compose")]


def test_install_accepts_the_bundle_image_reference_in_the_env_file(shim: Shim) -> None:
    out = bundle(shim)
    (out / ".env").write_text(f"TABAYYUN_API_IMAGE={API}\nTABAYYUN_WEB_IMAGE='{WEB}' # same as the bundle\n")
    result = shim.run(out / "install.sh", "--load-only")
    assert result.returncode == 0, result.stderr
    assert "images loaded" in result.stdout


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
    sums_files = list(out.glob("SHA256SUMS-*"))
    assert len(dumps) == 1 and len(caches) == 1 and len(sums_files) == 1
    assert dumps[0].read_text() == "PGDMP fake dump\n"
    assert caches[0].read_text() == "fake cache archive\n"
    sums = subprocess.run(["sha256sum", "-c", sums_files[0].name], cwd=out, capture_output=True, text=True)
    assert sums.returncode == 0, sums.stdout + sums.stderr
    assert sorted(p.name for p in out.glob("*")) == sorted(
        [dumps[0].name, caches[0].name, sums_files[0].name]
    )
    assert sums_files[0].name == f"SHA256SUMS-{dumps[0].name.removeprefix('tabayyun-').removesuffix('.dump')}"
    calls = shim.calls()
    execs = [c for c in calls if "exec" in c]
    assert any("pg_dump" in c and "-Fc" in c for c in execs)
    assert any("tar" in c and "/data/cache" in c for c in execs)
    assert result.stdout.count("sha256") == 2
    # The dump holds every tenant row: only the owner may read it.
    for path in (dumps[0], caches[0]):
        assert path.stat().st_mode & 0o077 == 0


def test_backup_twice_into_one_folder_keeps_both(shim: Shim) -> None:
    """Each backup has its own names and checksum file: the earlier backup stays verifiable."""
    out = shim.tmp_path / "backup"
    for _ in range(2):
        result = shim.run(BACKUP / "backup.sh", "--out", str(out), "--file", str(COMPOSE))
        assert result.returncode == 0, result.stderr
    assert len(list(out.glob("tabayyun-*.dump"))) == 2
    assert len(list(out.glob("cache-*.tar.gz"))) == 2
    sums_files = list(out.glob("SHA256SUMS-*"))
    assert len(sums_files) == 2
    for sums in sums_files:
        check = subprocess.run(["sha256sum", "-c", sums.name], cwd=out, capture_output=True, text=True)
        assert check.returncode == 0, check.stdout + check.stderr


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


@pytest.mark.skipif(os.geteuid() == 0, reason="root can create directories in a read-only folder")
def test_backup_stops_at_once_when_the_output_folder_is_unwritable(shim: Shim) -> None:
    """Only a taken stamp is retried: an unwritable --out exits 1 instead of spinning."""
    out = shim.tmp_path / "ro"
    out.mkdir()
    out.chmod(0o500)
    try:
        result = shim.run(BACKUP / "backup.sh", "--out", str(out), "--file", str(COMPOSE), timeout=15)
    finally:
        out.chmod(0o700)
    assert result.returncode == 1
    assert "cannot write to" in result.stderr
    assert not [c for c in shim.calls() if "pg_dump" in c]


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
    assert any("pg_isready" in c and "-h" in c and "127.0.0.1" in c for c in calls)
    assert ["compose", "-f", str(COMPOSE), "up", "-d"] in calls
    restores = [c for c in calls if "pg_restore" in c and "--list" not in c]
    # An empty target has nothing to drop: no --clean (TimescaleDB's restore sequence does not
    # call for it either). --force adds it, tested above.
    assert restores and all({"--clean", "--if-exists"} & set(c) == set() for c in restores)
    assert any("--exit-on-error" in c for c in restores)
    role_calls = [i for i, c in enumerate(calls) if "psql" in c and "CREATE ROLE tabayyun_app" in c[-1]]
    restore_calls = [i for i, c in enumerate(calls) if "pg_restore" in c and "--list" not in c]
    assert role_calls and restore_calls and role_calls[0] < restore_calls[0]


TIMESCALE_TOC = "1; 0 0 EXTENSION - timescaledb\n"


def test_restore_force_refuses_a_timescaledb_dump_over_a_non_empty_target(shim: Shim) -> None:
    """`pg_restore --clean` drops and recreates the extension in one session, which TimescaleDB
    refuses: --force on a compose dump would empty the target and then fail."""
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), tables="5", timescale="1", toc=TIMESCALE_TOC)
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE), "--force")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "empty database" in result.stderr
    calls = shim.calls()
    assert not [c for c in calls if "pg_restore" in c and "--list" not in c]
    assert not [c for c in calls if "psql" in c and "pre_restore" in c[-1]]


def test_restore_force_never_cleans_a_timescaledb_dump(shim: Shim) -> None:
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), tables="0", timescale="1", toc=TIMESCALE_TOC)
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE), "--force")
    assert result.returncode == 0, result.stderr
    restores = [c for c in shim.calls() if "pg_restore" in c and "--list" not in c]
    assert restores and all({"--clean", "--if-exists"} & set(c) == set() for c in restores)


def test_restore_runs_timescaledb_pre_and_post_restore(shim: Shim) -> None:
    """With TimescaleDB available (the compose database), pre_restore precedes pg_restore."""
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), timescale="1", toc=TIMESCALE_TOC)
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 0, result.stderr
    calls = shim.calls()
    create = [i for i, c in enumerate(calls) if "psql" in c and "CREATE EXTENSION" in c[-1]]
    pre = [i for i, c in enumerate(calls) if "psql" in c and "timescaledb_pre_restore" in c[-1]]
    restore = [i for i, c in enumerate(calls) if "pg_restore" in c and "--list" not in c]
    post = [i for i, c in enumerate(calls) if "psql" in c and "timescaledb_post_restore" in c[-1]]
    assert create and pre and restore and post
    assert create[0] < pre[0] < restore[0] < post[0]


def test_restore_calls_post_restore_after_a_failed_restore(shim: Shim) -> None:
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), timescale="1", toc=TIMESCALE_TOC, fail_restore=True)
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 1
    assert "pg_restore failed" in result.stderr
    calls = shim.calls()
    restore = [i for i, c in enumerate(calls) if "pg_restore" in c and "--list" not in c]
    post = [i for i, c in enumerate(calls) if "psql" in c and "timescaledb_post_restore" in c[-1]]
    assert restore and post and post[0] > restore[0]


def test_restore_without_timescaledb_never_calls_the_extension(shim: Shim) -> None:
    dump = write_dump(shim.tmp_path / "a.dump")
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 0, result.stderr
    called = [c[-1] for c in shim.calls() if "psql" in c]
    assert not [sql for sql in called if "pre_restore" in sql or "post_restore" in sql or "EXTENSION" in sql]


def test_restore_skips_timescaledb_for_a_plain_dump_on_a_timescale_server(shim: Shim) -> None:
    """Having the extension installed does not mean the dump uses it: a plain dump skips it."""
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), timescale="1", toc="1; 0 0 TABLE public runs postgres\n")
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 0, result.stderr
    called = [c[-1] for c in shim.calls() if "psql" in c]
    assert not [sql for sql in called if "pre_restore" in sql or "post_restore" in sql or "EXTENSION" in sql]


def test_restore_only_counts_the_extension_entry_not_the_word(shim: Shim) -> None:
    """A plain dump of a database called `tabayyun_timescaledb` names it in the TOC header, and
    a table may hold the word: only the extension's own TOC entry makes it a TimescaleDB dump."""
    dump = write_dump(shim.tmp_path / "a.dump")
    toc = (
        ";     dbname: tabayyun_timescaledb\n"
        "1; 0 0 TABLE public timescaledb_notes postgres\n"
        "2; 0 0 EXTENSION - plpgsql postgres\n"
    )
    shim.set_state(images=image_state(), tables="5", timescale="1", toc=toc)
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE), "--force")
    assert result.returncode == 0, result.stderr
    called = [c[-1] for c in shim.calls() if "psql" in c]
    assert not [sql for sql in called if "pre_restore" in sql or "CREATE EXTENSION" in sql]


def test_restore_finds_timescaledb_in_a_large_toc(shim: Shim) -> None:
    """`grep -q` exits at the first match: through a pipe, `printf` gets SIGPIPE on a large TOC
    and `pipefail` then reads as no match — the --force refusal would not run."""
    dump = write_dump(shim.tmp_path / "a.dump")
    toc = "1; 0 0 EXTENSION - timescaledb postgres\n" + "".join(
        f"{i}; 0 0 TABLE public t{i} postgres\n" for i in range(2, 20_000)
    )
    shim.set_state(images=image_state(), tables="5", timescale="1", toc=toc)
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE), "--force")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "empty database" in result.stderr
    calls = shim.calls()
    assert not [c for c in calls if "pg_restore" in c and "--list" not in c]


def test_restore_refuses_a_timescale_dump_without_the_extension(shim: Shim) -> None:
    """A dump that carries TimescaleDB cannot restore where the extension is not offered."""
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), timescale="0", toc=TIMESCALE_TOC)
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 1
    assert "uses TimescaleDB" in result.stderr
    restores = [c for c in shim.calls() if "pg_restore" in c and "--list" not in c]
    assert restores == []


def test_restore_stops_when_the_timescale_detection_fails(shim: Shim) -> None:
    """A failed detection must not silently skip the pre/post-restore calls."""
    dump = write_dump(shim.tmp_path / "a.dump")
    shim.set_state(images=image_state(), fail_timescale=True)
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 1
    assert "cannot query whether TimescaleDB is available" in result.stderr
    restores = [c for c in shim.calls() if "pg_restore" in c and "--list" not in c]
    assert restores == []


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


def test_restore_refuses_a_dump_that_fails_its_checksum_file(shim: Shim) -> None:
    """backup.sh leaves SHA256SUMS-<stamp> beside the dump: a mismatch stops before anything
    is restored (a truncated dump passes pg_restore --list)."""
    out = shim.tmp_path / "backup"
    out.mkdir()
    dump = write_dump(out / "tabayyun-20260101T000000Z.dump")
    digest = hashlib.sha256(b"another dump\n").hexdigest()
    (out / "SHA256SUMS-20260101T000000Z").write_text(f"{digest}  {dump.name}\n")
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 1
    assert "checksum mismatch" in result.stderr
    assert shim.calls() == []


def test_restore_accepts_a_dump_that_matches_its_checksum_file(shim: Shim) -> None:
    out = shim.tmp_path / "backup"
    out.mkdir()
    dump = write_dump(out / "tabayyun-20260101T000000Z.dump")
    digest = hashlib.sha256(dump.read_bytes()).hexdigest()
    (out / "SHA256SUMS-20260101T000000Z").write_text(f"{digest}  {dump.name}\n")
    result = shim.run(BACKUP / "restore.sh", "--dump", str(dump), "--file", str(COMPOSE))
    assert result.returncode == 0, result.stderr
    assert "schema revision: 0029" in result.stdout


def test_restore_refuses_a_missing_cache_archive_before_restoring(shim: Shim) -> None:
    """A typo in --cache must not restore the database first and exit 1 afterwards."""
    dump = write_dump(shim.tmp_path / "a.dump")
    result = shim.run(
        BACKUP / "restore.sh",
        "--dump",
        str(dump),
        "--cache",
        str(shim.tmp_path / "nope.tar.gz"),
        "--file",
        str(COMPOSE),
    )
    assert result.returncode == 1
    assert "cache archive not found" in result.stderr
    assert shim.calls() == []


def test_scripts_pass_bash_syntax_check() -> None:
    for script in sorted(list(AIRGAP.glob("*.sh")) + list(BACKUP.glob("*.sh"))):
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert result.returncode == 0, f"{script.name}: {result.stderr}"
