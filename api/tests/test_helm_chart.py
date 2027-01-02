"""The Helm chart draft of spec 053: files, the pinned database image and, when helm is
installed, lint and render. A runner without helm skips the nine helm tests and still checks
the files (three tests)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "tabayyun"
COMPOSE = ROOT / "deploy" / "compose.yaml"
HELM = shutil.which("helm")


def values() -> dict[str, Any]:
    loaded = yaml.safe_load((CHART / "values.yaml").read_text())
    assert isinstance(loaded, dict)
    return dict(loaded)


def helm(*args: str) -> subprocess.CompletedProcess[str]:
    assert HELM is not None
    return subprocess.run([HELM, *args], capture_output=True, text=True)


def render(*sets: str, expect_ok: bool = True) -> str:
    result = helm(
        "template",
        "t",
        str(CHART),
        "--set",
        "existingSecret=tabayyun-env",
        "--set",
        "api.tag=0.7.0",
        "--set",
        "web.tag=0.7.0",
        *sum((("--set", s) for s in sets), ()),
    )
    if expect_ok:
        assert result.returncode == 0, result.stderr
        return result.stdout
    assert result.returncode != 0
    return result.stderr


def docs(text: str) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all(text) if d]


def by_name(rendered: list[dict[str, Any]], suffix: str, kind: str = "Deployment") -> dict[str, Any]:
    found = [d for d in rendered if d["kind"] == kind and d["metadata"]["name"].endswith(suffix)]
    assert len(found) == 1, suffix
    return found[0]


def env_of(rendered: list[dict[str, Any]], suffix: str) -> dict[str, dict[str, Any]]:
    spec = by_name(rendered, suffix)["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e for e in spec["env"]}


def test_chart_files_exist() -> None:
    assert (CHART / "Chart.yaml").is_file()
    assert (CHART / "values.yaml").is_file()
    assert (CHART / "README.md").is_file()
    templates = sorted(p.name for p in (CHART / "templates").iterdir())
    assert "deployment-api.yaml" in templates
    assert "deployment-worker.yaml" in templates
    assert "deployment-plugin-worker.yaml" in templates
    assert "deployment-web.yaml" in templates
    assert "service-web.yaml" in templates
    assert "statefulset-postgres.yaml" in templates
    assert "service-postgres.yaml" in templates
    assert "ingress.yaml" in templates
    assert "configmap.yaml" in templates
    assert "_helpers.tpl" in templates


def test_database_image_matches_compose() -> None:
    found = re.search(r"^\s*image:\s*(timescale/timescaledb:\S+)\s*$", COMPOSE.read_text(), re.MULTILINE)
    assert found is not None
    assert values()["postgres"]["image"] == found.group(1)


def test_chart_has_no_secret_template_or_credentials() -> None:
    templates = list((CHART / "templates").iterdir())
    for template in templates:
        text = template.read_text()
        assert not re.search(r"^kind:\s*Secret\s*$", text, re.MULTILINE), template.name
        assert "stringData:" not in text, template.name
    text = (CHART / "values.yaml").read_text()
    assert "password:" not in text.lower()
    assert values()["existingSecret"] == ""


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_lints() -> None:
    result = helm("lint", str(CHART))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 chart(s) failed" in result.stdout


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_requires_existing_secret() -> None:
    result = helm("template", "t", str(CHART))
    assert result.returncode != 0
    assert "existingSecret" in result.stderr


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_requires_an_image_tag_or_digest() -> None:
    """No appVersion default: the chart passes password settings that no release reads yet."""
    untagged = helm(
        "template",
        "t",
        str(CHART),
        "--set",
        "existingSecret=tabayyun-env",
        "--set",
        "web.tag=0.7.0",
    )
    assert untagged.returncode != 0
    assert "api.tag or api.digest" in untagged.stderr
    no_web = helm(
        "template",
        "t",
        str(CHART),
        "--set",
        "existingSecret=tabayyun-env",
        "--set",
        "api.tag=0.7.0",
    )
    assert no_web.returncode != 0
    assert "web.tag or web.digest" in no_web.stderr


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_renders_the_default_stack() -> None:
    rendered = docs(render())
    kinds = sorted(f"{d['kind']}/{d['metadata']['name']}" for d in rendered)
    assert kinds == [
        "ConfigMap/t-tabayyun-config",
        "Deployment/t-tabayyun-api",
        "Deployment/t-tabayyun-web",
        "Deployment/t-tabayyun-worker",
        "Service/t-tabayyun-api",
        "Service/t-tabayyun-postgres",
        "Service/t-tabayyun-web",
        "StatefulSet/t-tabayyun-postgres",
    ]
    api = env_of(rendered, "-api")
    assert api["TABAYYUN_ENV"]["value"] == "prod"
    # The password travels as its own env key and the app percent-encodes it into the URL:
    # Kubernetes would insert $(VAR) unencoded, so a Secret value with @ would break the URL.
    assert api["TABAYYUN_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"] == "TABAYYUN_APP_DB_PASSWORD"
    migration_pw = api["TABAYYUN_MIGRATION_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"]
    assert migration_pw["key"] == "POSTGRES_PASSWORD"
    assert api["TABAYYUN_MIGRATION_DATABASE_URL"]["value"] == (
        "postgresql+psycopg://tabayyun@t-tabayyun-postgres:5432/tabayyun"
    )
    assert api["TABAYYUN_DATABASE_URL"]["value"] == (
        "postgresql+psycopg://tabayyun_app@t-tabayyun-postgres:5432/tabayyun"
    )
    assert "$(" not in api["TABAYYUN_DATABASE_URL"]["value"]
    worker = env_of(rendered, "-worker")
    assert worker["TABAYYUN_ROLE"]["value"] == "worker"
    assert worker["TABAYYUN_WORKER_QUEUES"]["value"] == "runs,maintenance,mail,fetch"
    # The table owner's migration URL belongs to the api only, as in compose.
    assert "TABAYYUN_MIGRATION_DATABASE_URL" not in worker
    assert "TABAYYUN_MIGRATION_DATABASE_PASSWORD" not in worker
    assert "TABAYYUN_DATABASE_URL" in worker
    # One source per setting: the ConfigMap carries only ENV and the proxy list; PUBLIC_URL
    # and TIMESCALE come from the Secret for api and worker alike.
    config = by_name(rendered, "-config", "ConfigMap")
    assert config["data"] == {"TABAYYUN_ENV": "prod", "TABAYYUN_TRUSTED_PROXIES": ""}
    # Workers import named Secret keys, never envFrom: the Secret also holds the owner's URL
    # and the database passwords.
    assert "POSTGRES_PASSWORD" not in worker
    assert "TABAYYUN_APP_DB_PASSWORD" not in worker
    assert worker["TABAYYUN_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "tabayyun-env",
        "key": "TABAYYUN_APP_DB_PASSWORD",
    }
    assert worker["TABAYYUN_SESSION_SECRET"]["valueFrom"]["secretKeyRef"] == {
        "name": "tabayyun-env",
        "key": "TABAYYUN_SESSION_SECRET",
        "optional": True,
    }
    api_spec = by_name(rendered, "-api")["spec"]["template"]["spec"]
    assert api_spec["containers"][0]["envFrom"][1]["secretRef"]["name"] == "tabayyun-env"
    worker_spec = by_name(rendered, "-worker")["spec"]["template"]["spec"]
    assert [list(ref) for ref in worker_spec["containers"][0]["envFrom"]] == [["configMapRef"]]
    # Liveness starts only after the startup window: migrations run before uvicorn answers.
    assert api_spec["containers"][0]["startupProbe"]["httpGet"]["path"] == "/healthz"
    web_env = env_of(rendered, "-web")
    assert web_env["TABAYYUN_API_UPSTREAM"]["value"] == "t-tabayyun-api:8000"
    # An empty TABAYYUN_TRUSTED_PROXIES would make Caddy trust no proxy at all: omitted.
    assert "TABAYYUN_TRUSTED_PROXIES" not in web_env
    proxies = env_of(docs(render("config.TABAYYUN_TRUSTED_PROXIES=10.0.0.0/8")), "-web")
    assert proxies["TABAYYUN_TRUSTED_PROXIES"]["value"] == "10.0.0.0/8"
    api_service = [d for d in rendered if d["kind"] == "Service" and d["metadata"]["name"].endswith("-api")]
    assert len(api_service) == 1 and api_service[0]["spec"]["ports"][0]["port"] == 8000
    web_service = [d for d in rendered if d["kind"] == "Service" and d["metadata"]["name"].endswith("-web")]
    assert {p["name"]: p["port"] for p in web_service[0]["spec"]["ports"]} == {"http": 80, "https": 443}
    mounts = {m["name"]: m["mountPath"] for m in api_spec["containers"][0]["volumeMounts"]}
    assert mounts == {"cache": "/data/cache", "files": "/data/files", "published": "/data/published"}
    volumes = {v["name"]: v for v in api_spec["volumes"]}
    assert volumes["cache"]["emptyDir"]["sizeLimit"] == "10Gi"
    shared = docs(render("cache.existingClaim=tabayyun-cache"))
    for suffix in ("-api", "-worker"):
        spec = by_name(shared, suffix)["spec"]["template"]["spec"]
        claim = {v["name"]: v for v in spec["volumes"]}["cache"]
        assert claim["persistentVolumeClaim"]["claimName"] == "tabayyun-cache"
    stateful = by_name(rendered, "-postgres", "StatefulSet")
    postgres = stateful["spec"]["template"]["spec"]["containers"][0]
    assert postgres["image"] == values()["postgres"]["image"]
    pg_env = {e["name"]: e for e in postgres["env"]}
    assert pg_env["PGDATA"]["value"] == "/var/lib/postgresql/data/pgdata"
    assert postgres["readinessProbe"]["exec"]["command"][:3] == ["pg_isready", "-h", "127.0.0.1"]
    assert stateful["spec"]["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"] == "20Gi"


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_worker_imports_every_setting_it_may_read() -> None:
    """The worker's named Secret imports stay in step with `Settings`: a field the api gets
    through envFrom but the worker does not (PUBLIC_URL, MASTER_KEY_PREVIOUS, ...) silently
    differs between the two, so a new setting cannot be forgotten here."""
    from tabayyun.settings import Settings

    # Fields the chart sets itself, that belong to the api alone (the owner's migration URL,
    # the live event streams, the passkey freshness), that only tests and the image build
    # use, or that only the Flight service reads (spec 091: `python -m tabayyun.flight`, a
    # role the chart does not deploy; nothing in the worker's module tree reads `flight_*`).
    # Every other field must reach the worker.
    api_only = {
        "env",
        "commit",
        "database_url",
        "database_password",
        "migration_database_url",
        "migration_database_password",
        "inline_jobs",
        "events_max_streams",
        "events_heartbeat_s",
        "events_max_age_s",
        "test_database_url",
        "passkey_fresh",
        "file_sources_root",
        "publish_root",
        "plugin_dir",
        "worker_queues",
        "flight_host",
        "flight_port",
        "flight_tls_cert",
        "flight_tls_key",
        "flight_allow_plaintext",
        "flight_slice_rows",
        "flight_max_streams",
    }
    # The list of the Flight service's settings is all of them: one added later is noticed.
    assert {name for name in Settings.model_fields if name.startswith("flight_")} <= api_only
    worker = env_of(docs(render()), "-worker")
    missing = sorted(
        f"TABAYYUN_{name.upper()}"
        for name in Settings.model_fields
        if name not in api_only and f"TABAYYUN_{name.upper()}" not in worker
    )
    assert missing == []
    # The Explorer's settings (spec 093) are read by the api's route alone, as the chart
    # and token limits are; like those they are named in the helper rather than left to the
    # api's envFrom, so the two roles cannot be told different values.
    explorer = {f"TABAYYUN_{name.upper()}" for name in Settings.model_fields if name.startswith("explorer_")}
    assert len(explorer) == 6 and explorer <= set(worker)
    # Licensing (spec 095) is enforced by the api and the worker alike (limits, check packs,
    # the periodic ticks): the public keys, the licence and the grace days reach both.
    licence = {f"TABAYYUN_{name.upper()}" for name in Settings.model_fields if name.startswith("licence")}
    assert len(licence) == 4 and licence <= set(worker)
    for key in ("TABAYYUN_PUBLIC_URL", "TABAYYUN_TIMESCALE", "TABAYYUN_MASTER_KEY_PREVIOUS"):
        assert worker[key]["valueFrom"]["secretKeyRef"] == {
            "name": "tabayyun-env",
            "key": key,
            "optional": True,
        }


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_renders_the_plugin_worker_when_enabled() -> None:
    rendered = docs(render("pluginWorker.enabled=true", "pluginWorker.pluginsClaim=my-plugins"))
    plugin = by_name(rendered, "-plugin-worker")
    env = {e["name"]: e for e in plugin["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["TABAYYUN_WORKER_QUEUES"]["value"] == "plugins"
    assert env["TABAYYUN_PLUGIN_DIR"]["value"] == "/plugins"
    assert "TABAYYUN_MIGRATION_DATABASE_URL" not in env
    assert "TABAYYUN_MIGRATION_DATABASE_PASSWORD" not in env
    assert "POSTGRES_PASSWORD" not in env
    plugin_spec = plugin["spec"]["template"]["spec"]
    assert [list(ref) for ref in plugin_spec["containers"][0]["envFrom"]] == [["configMapRef"]]
    assert env["TABAYYUN_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"] == "TABAYYUN_APP_DB_PASSWORD"
    assert env["TABAYYUN_MASTER_KEY"]["valueFrom"]["secretKeyRef"]["key"] == "TABAYYUN_MASTER_KEY"
    volumes = {v["name"]: v for v in plugin["spec"]["template"]["spec"]["volumes"]}
    assert volumes["plugins"]["persistentVolumeClaim"]["claimName"] == "my-plugins"
    assert volumes["cache"]["emptyDir"]["sizeLimit"] == "10Gi"
    api_mounts = {
        m["name"]: m
        for m in by_name(rendered, "-api")["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    }
    assert api_mounts["plugins"]["readOnly"] is True
    assert env_of(rendered, "-api")["TABAYYUN_PLUGIN_DIR"]["value"] == "/plugins"
    resources = plugin["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert resources["limits"] == {"cpu": "2", "memory": "6Gi"}
    overridden = docs(
        render(
            "pluginWorker.enabled=true",
            "pluginWorker.pluginsClaim=my-plugins",
            "pluginWorker.resources.limits.memory=2Gi",
        )
    )
    limits = by_name(overridden, "-plugin-worker")["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert limits["limits"]["memory"] == "2Gi"
    missing = render("pluginWorker.enabled=true", expect_ok=False)
    assert "pluginWorker.pluginsClaim" in missing


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_without_the_bundled_database_reads_the_urls_from_the_secret() -> None:
    rendered = docs(render("postgres.enabled=false"))
    names = [d["kind"] for d in rendered]
    assert "StatefulSet" not in names
    api = env_of(rendered, "-api")
    migration = api["TABAYYUN_MIGRATION_DATABASE_URL"]
    assert migration["valueFrom"]["secretKeyRef"] == {
        "name": "tabayyun-env",
        "key": "TABAYYUN_MIGRATION_DATABASE_URL",
        "optional": True,
    }
    database = api["TABAYYUN_DATABASE_URL"]
    assert api["TABAYYUN_DATABASE_URL"] == database
    assert "TABAYYUN_DATABASE_PASSWORD" not in api
    assert "TABAYYUN_MIGRATION_DATABASE_PASSWORD" not in api
    worker = env_of(rendered, "-worker")
    assert worker["TABAYYUN_DATABASE_URL"] == database
    assert "TABAYYUN_MIGRATION_DATABASE_URL" not in worker


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_renders_the_ingress_only_when_enabled() -> None:
    assert "Ingress" not in [d["kind"] for d in docs(render())]
    rendered = docs(
        render("ingress.enabled=true", "ingress.host=tabayyun.example.org", "ingress.tlsSecret=tabayyun-tls")
    )
    ingress = [d for d in rendered if d["kind"] == "Ingress"][0]
    assert ingress["spec"]["rules"][0]["host"] == "tabayyun.example.org"
    assert ingress["spec"]["tls"][0]["secretName"] == "tabayyun-tls"
    backend = ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
    assert backend["name"] == "t-tabayyun-web"


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_digest_wins_over_tag() -> None:
    rendered = docs(render("api.digest=sha256:" + "d" * 64, "web.tag=0.6.9"))
    api = by_name(rendered, "-api")["spec"]["template"]["spec"]["containers"][0]
    assert api["image"] == "ghcr.io/sira-labs/tabayyun-api@sha256:" + "d" * 64
    web = by_name(rendered, "-web")["spec"]["template"]["spec"]["containers"][0]
    assert web["image"] == "ghcr.io/sira-labs/tabayyun-web:0.6.9"
