"""Runtime configuration. Everything comes from environment variables or a mounted secret
file; nothing here has a real default for a secret (see docs/frontend/02-security-baseline.md).
"""

import base64
import binascii
import ipaddress
import re
import socket
from datetime import timedelta
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

SIGN_IN_METHODS = ("google", "github", "passkey")
# The job queues, as `tabayyun.jobs.names.QUEUES` (a test pins the two together): that package
# reads the settings when it is imported, so the names cannot come from there.
PLUGINS_QUEUE = "plugins"
RUNS_QUEUE = "runs"
QUEUES = (RUNS_QUEUE, "maintenance", "mail", "fetch", PLUGINS_QUEUE)
# The most partitions the run queue can be split into (spec 091), and their queues: `runs.0`
# to `runs.15`. A worker that serves `runs` serves all of them whatever
# `TABAYYUN_RUN_PARTITIONS` is, so no job is left behind when the number changes.
MAX_RUN_PARTITIONS = 16


def partition_queue(index: int) -> str:
    """The queue of one partition of the run queue: `runs.<index>`."""
    return f"{RUNS_QUEUE}.{index}"


PARTITION_QUEUES = tuple(partition_queue(k) for k in range(MAX_RUN_PARTITIONS))
# What a worker's node name may be (spec 091): it is a field of every log line and the
# worker's name in Procrastinate.
_NODE_NAME = re.compile(r"[A-Za-z0-9._-]{1,63}")


def default_node_name() -> str:
    """The host name as a node name: characters a node name may not hold become `-`, and it
    is cut to 63; `node` when the host has no name."""
    name = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname())[:63]
    return name or "node"


# The longest `TABAYYUN_SHARE_LINK_MAX_TTL` (spec 040).
SHARE_LINK_TTL_CEILING = timedelta(days=3650)
# The audit log's retention (spec 094): the shortest period the purge accepts, which the
# database function `tabayyun_purge_audit_events` enforces too (migration 0046), and the longest.
AUDIT_RETENTION_MIN_DAYS = 90
AUDIT_RETENTION_MAX_DAYS = 3650
# Offline licensing (spec 095): the most days after a licence's end during which what it
# allows still holds, and what the id of a public key may be.
LICENCE_GRACE_MAX_DAYS = 90
_LICENCE_KEY_ID = re.compile(r"[A-Za-z0-9._-]{1,32}")


def parse_licence_keys(value: str) -> dict[str, bytes]:
    """`TABAYYUN_LICENCE_PUBLIC_KEYS` as key id to the raw 32 bytes of an Ed25519 public key.

    Comma-separated `key_id:base64` pairs; an empty value is no key.

    Raises:
        ValueError: a pair without a colon, an id that is not 1 to 32 characters of letters,
            digits, `.`, `_` and `-`, a key that is not base64 of 32 bytes, or an id twice.
    """
    keys: dict[str, bytes] = {}
    for pair in (p.strip() for p in value.split(",")):
        if not pair:
            continue
        key_id, colon, encoded = pair.partition(":")
        key_id = key_id.strip()
        if not colon or not _LICENCE_KEY_ID.fullmatch(key_id):
            raise ValueError(
                "licence_public_keys must be comma-separated key_id:base64 pairs; a key id is 1 to "
                "32 characters of letters, digits, '.', '_' and '-'"
            )
        try:
            raw = base64.b64decode(encoded.strip(), validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(f"licence_public_keys: the key of {key_id!r} is not base64") from None
        if len(raw) != 32:
            raise ValueError(f"licence_public_keys: the key of {key_id!r} must decode to 32 bytes")
        if key_id in keys:
            raise ValueError(f"licence_public_keys names {key_id!r} twice")
        keys[key_id] = raw
    return keys


# Names of Python's `logging` levels that are not one of the four this setting has, each as
# the nearest of the four: `notset` writes everything, and there is no level above `error`.
LOG_LEVEL_ALIASES = {"notset": "debug", "warn": "warning", "critical": "error", "fatal": "error"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TABAYYUN_", env_file=".env", extra="ignore")

    env: str = Field(default="dev", description="dev | test | prod")
    log_format: Literal["json", "console"] | None = Field(
        default=None,
        description="json: one JSON object per line on stdout, for a log collector (spec 055); "
        "console: the same fields for a person. Unset means json in prod and console elsewhere.",
    )
    log_level: Literal["debug", "info", "warning", "error"] = Field(
        default="info", description="The least severe level the api and the worker write."
    )
    commit: str | None = Field(
        default=None,
        description="Git commit the image was built from; the image build sets it, and the "
        "release workflow compares it after a deploy.",
    )
    database_url: str = Field(
        default="postgresql+psycopg://tabayyun:tabayyun@localhost:5432/tabayyun",
        description="SQLAlchemy async URL of the app login (a member of tabayyun_app, spec 007) that "
        "the api and the worker use. Override in every non-dev environment.",
    )
    database_password: SecretStr | None = Field(
        default=None,
        description="When set, replaces the password of `database_url` and is percent-encoded "
        "into the URL, so a Secret value containing `@` or `/` still parses (the Helm chart "
        "passes it from the Secret key TABAYYUN_APP_DB_PASSWORD).",
    )
    migration_database_url: str | None = Field(
        default=None,
        description="URL of the table owner, used only by `python -m tabayyun.db.migrate`; unset "
        "means `database_url` (a single dev login).",
    )
    migration_database_password: SecretStr | None = Field(
        default=None,
        description="When set, replaces the password of `migration_database_url` and is "
        "percent-encoded into the URL (the Helm chart passes it from POSTGRES_PASSWORD).",
    )
    db_pool_size: int = Field(default=5, ge=1, description="Connection pool size per process.")
    db_pool_max_overflow: int = Field(default=10, ge=0, description="Extra connections beyond the pool size.")
    timescale: Literal["auto", "on", "off"] = Field(
        default="auto",
        description="auto: use TimescaleDB when the extension is available; on: require it; "
        "off: never create hypertables (Apache-2-only mode, ADR-0003).",
    )
    inline_jobs: bool = Field(
        default=False,
        description="Execute jobs in the API process (tests, single-process dev) instead of enqueueing them.",
    )
    worker_concurrency: int = Field(default=2, ge=1, description="Jobs one worker process runs concurrently.")
    events_max_streams: int = Field(
        default=200, ge=1, description="Live event streams (spec 030) one API process serves at a time."
    )
    events_heartbeat_s: float = Field(
        default=15.0, gt=0, description="Seconds of silence before a live event stream sends a keep-alive."
    )
    events_max_age_s: float = Field(
        default=900.0,
        gt=0,
        description="Seconds after which the API ends a live event stream; the browser connects again, "
        "which checks the session and the role again.",
    )
    test_database_url: str | None = Field(
        default=None,
        description="When set, pytest runs the database tests against this URL; otherwise they skip.",
    )
    cache_url: str = Field(
        default="./data/cache",
        # TABAYYUN_CACHE_DIR is the pre-spec-006 name, still set by older deployments.
        validation_alias=AliasChoices("TABAYYUN_CACHE_URL", "TABAYYUN_CACHE_DIR", "cache_url"),
        description="Parquet cache root: a local path, file:// or s3://bucket[/prefix] (spec 006).",
    )
    s3_endpoint: str | None = Field(default=None, description="S3 endpoint URL; unset means AWS.")
    s3_region: str = "us-east-1"
    s3_access_key_id: str | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_allow_http: bool = Field(
        default=False, description="Allow a plain-http S3 endpoint (internal network only)."
    )
    oidc_issuer: str | None = Field(default=None, description="OIDC issuer URL of the identity provider.")
    oidc_client_id: str = Field(default="tabayyun-api", description="Confidential client in the realm.")
    oidc_client_secret: SecretStr | None = None
    session_secret: SecretStr | None = Field(
        default=None, description="Key of the HMAC under which session and login-flow tokens are stored."
    )
    auth_mode: Literal["oidc", "dev"] | None = Field(
        default=None,
        description="oidc: sessions required (spec 013); dev: every request acts as the bootstrap user. "
        "Unset means oidc in prod and dev elsewhere; prod refuses dev.",
    )
    public_url: str | None = Field(
        default=None, description="External base URL; redirect URIs and the Origin check derive from it."
    )
    sign_in_methods: str = Field(
        default="google,github,passkey",
        description="Comma-separated sign-in buttons: google, github, passkey.",
    )
    admin_email: str | None = Field(
        default=None,
        description="Becomes owner of the default org at its first verified login while that org has no "
        "other owner (spec 013).",
    )
    session_idle: timedelta = Field(default=timedelta(hours=12), description="Idle timeout, e.g. 12h.")
    session_absolute: timedelta = Field(
        default=timedelta(days=30), description="Absolute lifetime, e.g. 30d."
    )
    passkey_fresh: timedelta = Field(
        default=timedelta(hours=12), description="How recent a passkey sign-in must be for admin actions."
    )
    # Invitation email (spec 014). No host: email is off and invitations still work.
    smtp_host: str | None = Field(default=None, description="SMTP relay host; unset turns email off.")
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_starttls: bool = Field(default=True, description="Require STARTTLS on the connection.")
    smtp_username: str | None = Field(default=None, description="Optional; the Workspace relay admits by IP.")
    smtp_password: SecretStr | None = Field(default=None)
    smtp_from: str | None = Field(default=None, description="Sender, e.g. `Tabayyun <tabayyun@example.com>`.")
    rate_limits: bool = Field(
        default=True,
        description="Rate limits on sign-in and admin routes (spec 015); off for load tests only.",
    )
    invitation_ttl: timedelta = Field(
        default=timedelta(days=14), description="How long an invitation stays open."
    )
    # Connectors (spec 021).
    master_key: SecretStr | None = Field(
        default=None,
        description="Base64 of 32 bytes; encrypts connector credentials (none stored without it).",
    )
    master_key_previous: SecretStr | None = Field(
        default=None, description="The key before a rotation; still decrypts until `tabayyun.secrets rotate`."
    )
    connector_allowed_networks: str = Field(
        default="", description="Comma-separated CIDRs of private networks connectors may reach."
    )
    connector_allow_public: bool = Field(
        default=True, description="Whether connectors may reach public addresses."
    )
    run_fetch_budget_s: int = Field(
        default=120, ge=0, description="Wall time a dataset run may spend fetching its gaps; 0 turns it off."
    )
    chart_max_rows: int = Field(
        default=10_000_000, ge=1, description="Raw rows one chart or profile request may read (spec 025)."
    )
    baseline_max_rows: int = Field(
        default=5_000_000, ge=1, description="Raw rows one baseline profile may read (spec 028)."
    )
    correction_max_rows: int = Field(
        default=5_000_000, ge=1, description="Rows one correction may read (spec 035)."
    )
    file_sources_root: str | None = Field(
        default=None,
        description="Folder `csv_dir` sources read under (spec 026); unset turns them off.",
    )
    # Publish targets and downloads (spec 038).
    publish_root: str = Field(
        default="./data/published",
        description=(
            "Folder Parquet publish targets write under: one folder per workspace, in it the "
            "targets' folders, one `{series id}.parquet` per series (spec 038)."
        ),
    )
    publish_max_rows: int = Field(
        default=5_000_000, ge=1, description="Rows of one series a publication writes (spec 038)."
    )
    export_max_rows: int = Field(
        default=2_000_000, ge=1, description="Rows one download of a series returns (spec 038)."
    )
    suggestion_window_days: int = Field(
        default=90,
        ge=1,
        description="Days back the feedback behind a threshold suggestion counts (spec 039).",
    )
    suggestion_min_signals: int = Field(
        default=3,
        ge=1,
        description="False positives and rejected corrections a threshold suggestion needs (spec 039).",
    )

    # Shares (spec 040).
    share_link_ttl: timedelta = Field(
        default=timedelta(days=30), description="Expiry of a share link made without one, e.g. 30d."
    )
    share_link_max_ttl: timedelta = Field(
        default=timedelta(days=365), description="The longest expiry a share link may have, e.g. 365d."
    )

    # API tokens (spec 087).
    api_token_default_days: int = Field(
        default=90, ge=1, description="Days an API token lives when it is issued without an expiry."
    )
    api_token_max_days: int = Field(
        default=366, ge=1, le=3660, description="The longest life an API token may be given, in days."
    )

    # Embeds (spec 088).
    embed_max_seconds: int = Field(
        default=3600,
        ge=60,
        le=3600,
        description="The longest life (`exp` − `iat`) an embed token may have, in seconds.",
    )

    # Audit-log retention (spec 094, ADR-0041).
    audit_retention_days: int = Field(
        default=0,
        ge=0,
        le=AUDIT_RETENTION_MAX_DAYS,
        description=(
            "Days an audit event is kept before the daily purge removes it: 0 keeps every "
            "event, otherwise 90 to 3650."
        ),
    )

    # Offline licensing (spec 095, ADR-0042). No public key: licensing is off and nothing is
    # checked or gated.
    licence_public_keys: str = Field(
        default="",
        description="Comma-separated `key_id:base64` pairs, each a raw 32-byte Ed25519 public key "
        "a licence may be signed with. Empty: licensing is off. Not a secret.",
    )
    licence_file: str | None = Field(
        default=None,
        description="Path of the licence file; read at start and again when the file changes. "
        "At most one of this and `licence`.",
    )
    licence: SecretStr | None = Field(
        default=None,
        description="The licence text itself, for an install path without a volume. At most one "
        "of this and `licence_file`.",
    )
    licence_grace_days: int = Field(
        default=14,
        ge=0,
        le=LICENCE_GRACE_MAX_DAYS,
        description="Days after a licence's `expires_at` during which what it allows still holds.",
    )

    # Plugin checks (spec 046, ADR-0025).
    plugin_dir: str | None = Field(
        default=None,
        description="Folder with one sub-folder per plugin (`plugin.yaml` and its Python files); "
        "unset: no plugins.",
    )
    plugin_sandbox: Literal["required", "relaxed"] = Field(
        default="required",
        description="required: plugin checks run only with every sandbox layer (limits, Landlock, "
        "seccomp); relaxed: with the layers the host has. Prod refuses relaxed.",
    )
    plugin_timeout_s: float = Field(
        default=30, gt=0, le=3600, description="Wall-clock seconds of one plugin check on one series."
    )
    plugin_memory_mb: int = Field(
        default=2048, ge=256, le=1_048_576, description="Address-space limit of a plugin child, in MiB."
    )
    plugin_cpu_s: int = Field(default=300, ge=1, le=86_400, description="CPU seconds of one plugin child.")
    worker_queues: str | None = Field(
        default=None,
        description="Comma-separated queues this worker serves (runs, maintenance, mail, fetch, plugins, "
        "and the partitions runs.0 to runs.15); unset: every queue, and `plugins` only when "
        "`plugin_dir` is set. `runs` is the unpartitioned queue and every partition (spec 091).",
    )

    # Workers on several nodes and queue partitions (spec 091).
    node_name: str = Field(
        default_factory=default_node_name,
        description="Names this node: the worker's name in Procrastinate and the field `node` of its "
        "log lines. At most 63 characters of letters, digits, `.`, `_` and `-`; unset: the host name.",
    )
    worker_stalled_after_s: int = Field(
        default=120,
        ge=30,
        le=3600,
        description="Seconds without a heartbeat after which a worker counts as dead and its running "
        "jobs are queued again.",
    )
    run_partitions: int = Field(
        default=1,
        ge=1,
        le=MAX_RUN_PARTITIONS,
        description="Partitions of the run queue. 1: every run job is on `runs`. N: the jobs of a "
        "workspace are on `runs.<crc32 of its id mod N>`. Set it alike on the api and the workers.",
    )
    queue_unserved_after_s: int = Field(
        default=900,
        ge=60,
        le=86_400,
        description="Seconds the oldest due job of a queue may wait before `queue.unserved` is logged.",
    )

    # Arrow Flight service (spec 091, ADR-0038): a process of its own, `python -m tabayyun.flight`.
    flight_host: str = Field(default="0.0.0.0", description="Address the Flight service listens on.")  # noqa: S104
    flight_port: int = Field(default=8815, ge=1, le=65535, description="Port of the Flight service.")
    flight_tls_cert: str | None = Field(
        default=None, description="Path of the PEM certificate chain the Flight service serves TLS with."
    )
    flight_tls_key: str | None = Field(
        default=None, description="Path of the PEM private key of `flight_tls_cert`."
    )
    flight_allow_plaintext: bool = Field(
        default=False,
        description="Lets the Flight service start without TLS in prod: a proxy in front terminates it.",
    )
    flight_slice_rows: int = Field(
        default=1_000_000,
        ge=1000,
        le=50_000_000,
        description="Rows (by the series' coverage) of one slice of time the Flight service reads and "
        "holds while it streams a window.",
    )
    flight_max_streams: int = Field(
        default=8, ge=1, le=1024, description="Flight streams served at a time; one more gets Unavailable."
    )

    # Explorer (spec 093, ADR-0040): SQL over the cache, each query in a process of its own.
    explorer_enabled: bool = Field(
        default=True, description="Serves the Explorer's query route; false answers 404 there."
    )
    explorer_timeout_s: int = Field(
        default=10,
        ge=1,
        le=300,
        description="Wall-clock seconds of one Explorer query, from the start of its process; then "
        "it is killed.",
    )
    explorer_max_input_rows: int = Field(
        default=2_000_000,
        ge=1000,
        le=50_000_000,
        description="Rows the tables of one Explorer query may hold together.",
    )
    explorer_max_result_rows: int = Field(
        default=10_000, ge=1, le=100_000, description="Rows an Explorer query returns; more are cut."
    )
    explorer_memory_mb: int = Field(
        default=512,
        ge=64,
        le=16_384,
        description="Memory pool of one Explorer query in MiB; its process's address-space limit is "
        "set from it.",
    )
    explorer_max_concurrent: int = Field(
        default=2, ge=1, le=16, description="Explorer queries one api process runs at a time."
    )

    @field_validator(
        "session_idle",
        "session_absolute",
        "passkey_fresh",
        "invitation_ttl",
        "share_link_ttl",
        "share_link_max_ttl",
        mode="before",
    )
    @classmethod
    def _duration(cls, value: object) -> object:
        """Accept `30s`, `15m`, `12h` and `30d` besides pydantic's own duration forms."""
        if isinstance(value, str) and (m := re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", value)):
            unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[m.group(2)]
            return timedelta(**{unit: int(m.group(1))})
        return value

    @field_validator("audit_retention_days")
    @classmethod
    def _audit_retention(cls, value: int) -> int:
        """Zero (keep everything) or at least the floor the database enforces as well."""
        if 0 < value < AUDIT_RETENTION_MIN_DAYS:
            raise ValueError(
                f"audit_retention_days must be 0 (keep every event) or {AUDIT_RETENTION_MIN_DAYS} "
                f"to {AUDIT_RETENTION_MAX_DAYS}"
            )
        return value

    @field_validator("licence_public_keys")
    @classmethod
    def _licence_public_keys(cls, value: str) -> str:
        """Every entry a `key_id:base64` pair of a 32-byte key; normalised and comma-joined.
        A malformed list stops the process at start (spec 095)."""
        keys = parse_licence_keys(value)
        return ",".join(f"{key_id}:{base64.b64encode(raw).decode()}" for key_id, raw in keys.items())

    @model_validator(mode="after")
    def _one_licence_source(self) -> Self:
        """The licence comes from a file or from the setting itself, never from both."""
        if self.licence_file is not None and self.licence is not None:
            raise ValueError("set TABAYYUN_LICENCE_FILE or TABAYYUN_LICENCE, not both")
        return self

    @property
    def licence_keys(self) -> dict[str, bytes]:
        """`licence_public_keys` parsed: key id to the raw public key. Empty: licensing is off."""
        return parse_licence_keys(self.licence_public_keys)

    @model_validator(mode="after")
    def _share_ttls(self) -> Self:
        """Both share durations positive, and the default expiry within the longest one."""
        if self.share_link_ttl <= timedelta(0):
            raise ValueError("share_link_ttl must be positive")
        if self.share_link_max_ttl < self.share_link_ttl:
            raise ValueError("share_link_max_ttl must be at least share_link_ttl")
        if self.share_link_max_ttl > SHARE_LINK_TTL_CEILING:
            # Far beyond any use, and an expiry computed from it could leave the calendar.
            raise ValueError(f"share_link_max_ttl must be at most {SHARE_LINK_TTL_CEILING.days} days")
        return self

    @field_validator("log_format", mode="before")
    @classmethod
    def _log_format(cls, value: object) -> object:
        """Trimmed and lower-case; an empty value (a blank field of a deployment form) is unset."""
        if not isinstance(value, str):
            return value
        return value.strip().lower() or None

    @field_validator("log_level", mode="before")
    @classmethod
    def _log_level(cls, value: object) -> object:
        """Trimmed and lower-case (`INFO` was this setting's default before spec 055); an empty
        value is the default. Before spec 055 the setting took any text and nothing read it,
        so the other names Python's `logging` has are taken as the level they mean, and an
        install that had one of them set still starts."""
        if not isinstance(value, str):
            return value
        name = value.strip().lower() or "info"
        return LOG_LEVEL_ALIASES.get(name, name)

    @field_validator(
        "plugin_dir",
        "worker_queues",
        "flight_tls_cert",
        "flight_tls_key",
        "licence_file",
        "licence",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        """Trimmed; an empty value (a variable a deployment form leaves blank) is unset."""
        if not isinstance(value, str):
            return value
        return value.strip() or None

    @field_validator("plugin_dir")
    @classmethod
    def _plugin_dir(cls, value: str | None) -> str | None:
        """An absolute path: the child runs in another working directory."""
        if value is not None and not PurePosixPath(value).is_absolute():
            raise ValueError("must be an absolute path")
        return value

    @field_validator("worker_queues")
    @classmethod
    def _worker_queues(cls, value: str | None) -> str | None:
        """Known queue names (the partitions `runs.0` to `runs.15` among them), each once;
        normalised and comma-joined."""
        if value is None:
            return None
        names = list(dict.fromkeys(q.strip() for q in value.split(",") if q.strip()))
        unknown = sorted(set(names) - set(QUEUES) - set(PARTITION_QUEUES))
        if unknown or not names:
            raise ValueError(
                f"worker_queues must name some of {', '.join(QUEUES)} or the partitions "
                f"{PARTITION_QUEUES[0]} to {PARTITION_QUEUES[-1]}; got {value!r}"
            )
        return ",".join(names)

    @field_validator("node_name", mode="before")
    @classmethod
    def _node_name(cls, value: object) -> object:
        """Trimmed; an empty value is the host name; anything else must be a node name."""
        if not isinstance(value, str):
            return value
        name = value.strip()
        if not name:
            return default_node_name()
        if not _NODE_NAME.fullmatch(name):
            raise ValueError("node_name must be 1 to 63 characters of letters, digits, '.', '_' and '-'")
        return name

    @field_validator("flight_host", mode="before")
    @classmethod
    def _flight_host(cls, value: object) -> object:
        """Trimmed; an empty value is every address."""
        if not isinstance(value, str):
            return value
        return value.strip() or "0.0.0.0"  # noqa: S104

    @model_validator(mode="after")
    def _flight_tls_pair(self) -> Self:
        """The Flight certificate and its key come together or not at all."""
        if (self.flight_tls_cert is None) != (self.flight_tls_key is None):
            raise ValueError("set both TABAYYUN_FLIGHT_TLS_CERT and TABAYYUN_FLIGHT_TLS_KEY, or neither")
        return self

    @model_validator(mode="after")
    def _plugin_sandbox_in_prod(self) -> Self:
        """Prod never runs plugin code with a partial sandbox (ADR-0025). Checked here and not
        in `require_secrets_in_prod`, which only the API calls: the worker runs the plugins."""
        if self.env == "prod" and self.plugin_sandbox == "relaxed":
            raise ValueError("TABAYYUN_PLUGIN_SANDBOX=relaxed is refused with TABAYYUN_ENV=prod")
        return self

    @property
    def served_queues(self) -> tuple[str, ...]:
        """The queues a worker with these settings serves: `worker_queues` when set, else every
        queue, with `plugins` only when this worker has a plugin directory (a worker without
        one would take the run and skip every plugin check as not installed).

        `runs` stands for the unpartitioned queue and every partition (`runs.0` to `runs.15`),
        whatever `run_partitions` is (spec 091): a worker that serves `runs` leaves no job
        behind when the number of partitions changes. A worker that names partitions and not
        `runs` serves those only."""
        if self.worker_queues is not None:
            named = self.worker_queues.split(",")
        else:
            named = [q for q in QUEUES if q != PLUGINS_QUEUE or self.plugin_dir is not None]
        served: list[str] = []
        for name in named:
            served += [name, *PARTITION_QUEUES] if name == RUNS_QUEUE else [name]
        return tuple(dict.fromkeys(served))

    @property
    def flight_tls(self) -> bool:
        """Whether the Flight service serves TLS itself (a certificate and its key are set)."""
        return self.flight_tls_cert is not None and self.flight_tls_key is not None

    def require_flight_in_prod(self) -> None:
        """What the Flight service refuses to start without in prod (spec 091): the session
        secret its tokens are hashed under, a database URL that is no placeholder, and TLS,
        unless `flight_allow_plaintext` says a proxy in front terminates it. Called by
        `python -m tabayyun.flight` only: the api and the worker do not serve Flight."""
        if self.env != "prod":
            return
        problems: list[str] = []
        if not self.session_secret or _is_placeholder(self.session_secret.get_secret_value()):
            problems.append("TABAYYUN_SESSION_SECRET")
        if "tabayyun:tabayyun@" in self.database_url or _is_placeholder(self.database_url):
            problems.append("TABAYYUN_DATABASE_URL")
        if not self.flight_tls and not self.flight_allow_plaintext:
            problems.append(
                "TABAYYUN_FLIGHT_TLS_CERT/TABAYYUN_FLIGHT_TLS_KEY (or TABAYYUN_FLIGHT_ALLOW_PLAINTEXT=true "
                "behind a proxy that terminates TLS)"
            )
        if problems:
            raise RuntimeError(
                f"refusing to start flight in prod: missing or placeholder settings {problems}"
            )

    @field_validator("cache_url", "s3_endpoint", "s3_region", "s3_access_key_id", mode="before")
    @classmethod
    def _store_text(cls, value: object) -> object:
        """Trim the store settings and refuse quotes around them: a deployment form keeps both
        literally, and the S3 client cannot build a request URL from them. A quote inside a
        local cache path is allowed; the core refuses one inside an S3 endpoint."""
        if not isinstance(value, str):
            return value
        text = value.strip()
        if text[:1] in ("'", '"') or text[-1:] in ("'", '"'):
            raise ValueError("remove the quotes around the value")
        return text

    @field_validator("master_key", "master_key_previous")
    @classmethod
    def _master_key(cls, value: SecretStr | None) -> SecretStr | None:
        """32 bytes of base64 or nothing: a wrong key is never right, so refuse it in every env."""
        if value is None or not value.get_secret_value().strip():
            return None
        try:
            raw = base64.b64decode(value.get_secret_value().strip(), validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("master_key must be base64") from None
        if len(raw) != 32:
            raise ValueError("master_key must decode to 32 bytes (openssl rand -base64 32)")
        return value

    @field_validator("connector_allowed_networks")
    @classmethod
    def _networks(cls, value: str) -> str:
        """Every entry a CIDR (or address); normalised and comma-joined."""
        try:
            nets = [str(ipaddress.ip_network(p.strip(), strict=False)) for p in value.split(",") if p.strip()]
        except ValueError as exc:
            raise ValueError(f"connector_allowed_networks: {exc}") from None
        return ",".join(nets)

    @property
    def allowed_networks(self) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """`connector_allowed_networks` parsed."""
        return tuple(ipaddress.ip_network(n) for n in self.connector_allowed_networks.split(",") if n)

    @field_validator("file_sources_root", mode="before")
    @classmethod
    def _files_root(cls, value: object) -> object:
        """Trimmed; empty is unset; otherwise an absolute path."""
        if not isinstance(value, str):
            return value
        text = value.strip()
        if not text:
            return None
        if not PurePosixPath(text).is_absolute():
            raise ValueError("must be an absolute path")
        return text

    @property
    def files_root(self) -> Path | None:
        """`file_sources_root` resolved (it need not exist yet), or None when unset."""
        return None if self.file_sources_root is None else Path(self.file_sources_root).resolve()

    @field_validator("publish_root", mode="before")
    @classmethod
    def _publish_root(cls, value: object) -> object:
        """Trimmed; empty is the default folder."""
        if not isinstance(value, str):
            return value
        return value.strip() or "./data/published"

    @property
    def publish_path(self) -> Path:
        """`publish_root` resolved; it need not exist yet, a publication creates it."""
        return Path(self.publish_root).resolve()

    @field_validator("sign_in_methods")
    @classmethod
    def _methods(cls, value: str) -> str:
        """Only known methods, at least one."""
        methods = [m.strip() for m in value.split(",") if m.strip()]
        unknown = sorted(set(methods) - set(SIGN_IN_METHODS))
        if unknown or not methods:
            raise ValueError(f"sign_in_methods must name some of {', '.join(SIGN_IN_METHODS)}; got {value!r}")
        return ",".join(dict.fromkeys(methods))

    @property
    def resolved_auth_mode(self) -> Literal["oidc", "dev"]:
        """The auth mode in force: the setting, else oidc in prod and dev elsewhere."""
        if self.auth_mode is not None:
            return self.auth_mode
        return "oidc" if self.env == "prod" else "dev"

    @property
    def resolved_log_format(self) -> Literal["json", "console"]:
        """The log format in force: the setting, else json in prod and console elsewhere."""
        if self.log_format is not None:
            return self.log_format
        return "json" if self.env == "prod" else "console"

    @property
    def enabled_sign_in_methods(self) -> tuple[str, ...]:
        """The sign-in methods the login page offers, in the configured order."""
        return tuple(self.sign_in_methods.split(","))

    @property
    def mail_enabled(self) -> bool:
        """Whether invitation emails are sent (an SMTP host is set)."""
        return bool((self.smtp_host or "").strip())

    @model_validator(mode="after")
    def _api_token_days(self) -> Self:
        """The default life of an API token is within the longest one."""
        if self.api_token_default_days > self.api_token_max_days:
            raise ValueError("api_token_default_days must be at most api_token_max_days")
        return self

    @model_validator(mode="after")
    def _database_password_overrides(self) -> Self:
        """Put the optional password settings into the URLs, percent-encoded.

        A Helm Secret value can hold any character; the chart cannot encode it at render time
        (Kubernetes expands `$(VAR)` verbatim), so the URL is assembled here where SQLAlchemy
        quotes the password. The raw Secret value stays unchanged for other consumers.
        """
        if self.database_password is not None:
            self.database_url = _with_password(self.database_url, self.database_password.get_secret_value())
        if self.migration_database_password is not None:
            if not self.migration_database_url:
                raise ValueError("migration_database_password requires migration_database_url")
            self.migration_database_url = _with_password(
                self.migration_database_url, self.migration_database_password.get_secret_value()
            )
        return self

    @property
    def migration_url(self) -> str:
        """The owner URL migrations run with: `migration_database_url`, else `database_url`."""
        return self.migration_database_url or self.database_url

    def require_secrets_in_prod(self) -> None:
        """Refuse to start in prod with placeholder or missing secrets.

        With the OIDC login (the prod default, spec 013) the public URL, the issuer, the client
        secret and the admin email are required too; the dev auth mode is refused.
        """
        if self.env != "prod":
            return
        problems: list[str] = []
        if not self.session_secret or _is_placeholder(self.session_secret.get_secret_value()):
            problems.append("TABAYYUN_SESSION_SECRET")
        if "tabayyun:tabayyun@" in self.database_url or _is_placeholder(self.database_url):
            problems.append("TABAYYUN_DATABASE_URL")
        if self.migration_database_url and (
            "tabayyun:tabayyun@" in self.migration_database_url
            or _is_placeholder(self.migration_database_url)
        ):
            problems.append("TABAYYUN_MIGRATION_DATABASE_URL")
        if self.oidc_client_secret and _is_placeholder(self.oidc_client_secret.get_secret_value()):
            problems.append("TABAYYUN_OIDC_CLIENT_SECRET")
        if self.resolved_auth_mode == "dev":
            problems.append("TABAYYUN_AUTH_MODE (dev is not allowed in prod)")
        else:
            problems += self._oidc_problems()
        if self.s3_secret_access_key and _is_placeholder(self.s3_secret_access_key.get_secret_value()):
            problems.append("TABAYYUN_S3_SECRET_ACCESS_KEY")
        if self.cache_url.startswith("s3://") and not (self.s3_access_key_id and self.s3_secret_access_key):
            problems.append("TABAYYUN_S3_ACCESS_KEY_ID/TABAYYUN_S3_SECRET_ACCESS_KEY")
        problems += self._mail_problems()
        if problems:
            raise RuntimeError(f"refusing to start in prod: missing or placeholder settings {problems}")

    def _oidc_problems(self) -> list[str]:
        """Settings the OIDC login needs in prod (spec 013)."""
        problems: list[str] = []
        url = urlsplit(self.public_url or "")
        if url.scheme != "https" or not url.netloc or url.path not in ("", "/"):
            problems.append("TABAYYUN_PUBLIC_URL (an https origin)")
        if not (self.oidc_issuer or "").startswith("https://"):
            problems.append("TABAYYUN_OIDC_ISSUER")
        if not self.oidc_client_secret:
            problems.append("TABAYYUN_OIDC_CLIENT_SECRET")
        if not (self.admin_email or "").strip():
            # Without it no login could become owner: the bootstrap owner has no login.
            problems.append("TABAYYUN_ADMIN_EMAIL")
        return problems

    def _mail_problems(self) -> list[str]:
        """With email on, a real sender and no placeholder password (spec 014)."""
        if not self.mail_enabled:
            return []
        problems: list[str] = []
        sender = (self.smtp_from or "").lower()
        if "@" not in sender or any(word in sender for word in ("change-me", "changeme", "placeholder")):
            problems.append("TABAYYUN_SMTP_FROM")
        if self.smtp_password and _is_placeholder(self.smtp_password.get_secret_value()):
            problems.append("TABAYYUN_SMTP_PASSWORD")
        return problems


def _with_password(url: str, password: str) -> str:
    """The URL with `password` as its password; SQLAlchemy percent-encodes it when rendering."""
    return make_url(url).set(password=password).render_as_string(hide_password=False)


def _is_placeholder(value: str) -> bool:
    """True for change-me style values and anything shorter than 16 characters."""
    lowered = value.lower()
    return (
        "change-me" in lowered or "changeme" in lowered or "placeholder" in lowered or len(value.strip()) < 16
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, read once from the environment."""
    return Settings()
