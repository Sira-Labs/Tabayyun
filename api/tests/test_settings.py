import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from tabayyun.settings import Settings

DB_ENV = ("TABAYYUN_TIMESCALE", "TABAYYUN_DB_POOL_SIZE", "TABAYYUN_DB_POOL_MAX_OVERFLOW")


def _clear_db_env(monkeypatch) -> None:
    """Remove the database variables so defaults are observable."""
    for name in DB_ENV:
        monkeypatch.delenv(name, raising=False)


def test_timescale_mode_values(monkeypatch):
    """auto is the default; only auto, on and off are accepted; the env var overrides."""
    _clear_db_env(monkeypatch)
    assert Settings().timescale == "auto"
    for mode in ("auto", "on", "off"):
        assert Settings(timescale=mode).timescale == mode
    with pytest.raises(ValidationError):
        Settings(timescale="maybe")
    monkeypatch.setenv("TABAYYUN_TIMESCALE", "off")
    assert Settings().timescale == "off"


def test_pool_settings(monkeypatch):
    """Pool defaults are 5/10, env vars override, and a zero pool size is rejected."""
    _clear_db_env(monkeypatch)
    s = Settings()
    assert (s.db_pool_size, s.db_pool_max_overflow) == (5, 10)
    monkeypatch.setenv("TABAYYUN_DB_POOL_SIZE", "12")
    monkeypatch.setenv("TABAYYUN_DB_POOL_MAX_OVERFLOW", "0")
    s = Settings()
    assert (s.db_pool_size, s.db_pool_max_overflow) == (12, 0)
    with pytest.raises(ValidationError):
        Settings(db_pool_size=0)


def test_job_settings(monkeypatch):
    """Jobs are enqueued by default; inline mode and worker concurrency come from the env."""
    monkeypatch.delenv("TABAYYUN_INLINE_JOBS", raising=False)
    monkeypatch.delenv("TABAYYUN_WORKER_CONCURRENCY", raising=False)
    s = Settings()
    assert (s.inline_jobs, s.worker_concurrency) == (False, 2)
    monkeypatch.setenv("TABAYYUN_INLINE_JOBS", "true")
    monkeypatch.setenv("TABAYYUN_WORKER_CONCURRENCY", "4")
    s = Settings()
    assert (s.inline_jobs, s.worker_concurrency) == (True, 4)
    with pytest.raises(ValidationError):
        Settings(worker_concurrency=0)


def test_test_database_url_defaults_to_unset(monkeypatch):
    """The database tests skip unless the URL is set explicitly."""
    monkeypatch.delenv("TABAYYUN_TEST_DATABASE_URL", raising=False)
    assert Settings().test_database_url is None


CACHE_ENV = (
    "TABAYYUN_CACHE_URL",
    "TABAYYUN_CACHE_DIR",
    "TABAYYUN_S3_ACCESS_KEY_ID",
    "TABAYYUN_S3_SECRET_ACCESS_KEY",
)


def test_cache_url_and_legacy_name(monkeypatch):
    """TABAYYUN_CACHE_URL wins; the pre-spec-006 TABAYYUN_CACHE_DIR still works on its own."""
    for name in CACHE_ENV:
        monkeypatch.delenv(name, raising=False)
    assert Settings().cache_url == "./data/cache"
    monkeypatch.setenv("TABAYYUN_CACHE_DIR", "/data/cache")
    assert Settings().cache_url == "/data/cache"
    monkeypatch.setenv("TABAYYUN_CACHE_URL", "s3://tabayyun-cache")
    assert Settings().cache_url == "s3://tabayyun-cache"
    assert Settings(cache_url="/tmp/x").cache_url == "/tmp/x"


def test_store_settings_are_trimmed_and_refuse_quotes(monkeypatch):
    """A deployment form keeps trailing spaces and quotes; spaces go, quotes are refused."""
    for name in CACHE_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TABAYYUN_CACHE_URL", " s3://tabayyun-cache \n")
    monkeypatch.setenv("TABAYYUN_S3_ENDPOINT", "http://srv-captain--rustfs:9000 ")
    settings = Settings()
    assert (settings.cache_url, settings.s3_endpoint) == (
        "s3://tabayyun-cache",
        "http://srv-captain--rustfs:9000",
    )
    for quoted in ('"http://srv-captain--rustfs:9000"', "'http://srv-captain--rustfs:9000"):
        monkeypatch.setenv("TABAYYUN_S3_ENDPOINT", quoted)
        with pytest.raises(ValidationError, match="remove the quotes"):
            Settings()
    # A quote inside a local path is part of the path.
    monkeypatch.delenv("TABAYYUN_S3_ENDPOINT")
    monkeypatch.setenv("TABAYYUN_CACHE_URL", "/data/o'brien/cache")
    assert Settings().cache_url == "/data/o'brien/cache"


def _prod(**overrides) -> Settings:
    """A prod configuration that passes, with `overrides` applied."""
    base = {
        "env": "prod",
        "database_url": "postgresql+psycopg://u:a-long-real-password@db:5432/t",
        "session_secret": "a" * 32,
        "public_url": "https://tabayyun.example.org",
        "oidc_issuer": "https://keycloak.example.org/realms/tabayyun",
        "oidc_client_secret": "c" * 32,
        "admin_email": "owner@example.org",
    }
    return Settings(**{**base, **overrides})


def test_prod_refuses_s3_without_credentials_or_with_placeholders(monkeypatch):
    """An s3:// cache needs both keys in prod, and the secret must not be a placeholder."""
    for name in CACHE_ENV:
        monkeypatch.delenv(name, raising=False)
    _prod().require_secrets_in_prod()
    _prod(cache_url="s3://c", s3_access_key_id="key", s3_secret_access_key="s" * 32).require_secrets_in_prod()
    with pytest.raises(RuntimeError, match="TABAYYUN_S3_ACCESS_KEY_ID"):
        _prod(cache_url="s3://c").require_secrets_in_prod()
    with pytest.raises(RuntimeError, match="TABAYYUN_S3_SECRET_ACCESS_KEY"):
        placeholder = _prod(cache_url="s3://c", s3_access_key_id="key", s3_secret_access_key="change-me")
        placeholder.require_secrets_in_prod()


def test_migration_url_falls_back_to_the_app_url(monkeypatch):
    """Migrations use TABAYYUN_MIGRATION_DATABASE_URL when set, else the app's URL (spec 007)."""
    monkeypatch.delenv("TABAYYUN_MIGRATION_DATABASE_URL", raising=False)
    app = "postgresql+psycopg://tabayyun_app:pw@db/tabayyun"
    owner = "postgresql+psycopg://tabayyun:pw@db/tabayyun"
    assert Settings(database_url=app).migration_url == app
    assert Settings(database_url=app, migration_database_url=owner).migration_url == owner


def test_database_password_settings_are_percent_encoded_into_the_urls(monkeypatch):
    """A Helm Secret value can contain @ or /: the password setting is quoted into the URL."""
    for name in ("TABAYYUN_DATABASE_PASSWORD", "TABAYYUN_MIGRATION_DATABASE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(
        database_url="postgresql+psycopg://tabayyun_app@db:5432/tabayyun",
        database_password="alpha@beta/1",
        migration_database_url="postgresql+psycopg://tabayyun@db:5432/tabayyun",
        migration_database_password="own@pw:1",
    )
    app = make_url(s.database_url)
    assert (app.username, app.password, app.host) == ("tabayyun_app", "alpha@beta/1", "db")
    owner = make_url(s.migration_url)
    assert (owner.username, owner.password) == ("tabayyun", "own@pw:1")
    assert "%40" in s.database_url and "%2F" in s.database_url
    assert "alpha@beta" not in s.database_url
    # Without the setting the URL stays as given (compose and local runs).
    plain = "postgresql+psycopg://tabayyun_app:pw@db/tabayyun"
    assert Settings(database_url=plain).database_url == plain
    monkeypatch.setenv("TABAYYUN_DATABASE_PASSWORD", "from@env")
    assert make_url(Settings(database_url="postgresql+psycopg://u@db/t").database_url).password == "from@env"
    with pytest.raises(ValidationError, match="migration_database_url"):
        Settings(migration_database_url=None, migration_database_password="x")


def test_prod_refuses_a_placeholder_migration_url():
    """A placeholder owner URL is refused in prod like the app URL."""
    s = _prod(migration_database_url="postgresql+psycopg://tabayyun:tabayyun@db/tabayyun")
    with pytest.raises(RuntimeError, match="TABAYYUN_MIGRATION_DATABASE_URL"):
        s.require_secrets_in_prod()


AUTH_ENV = (
    "TABAYYUN_AUTH_MODE",
    "TABAYYUN_PUBLIC_URL",
    "TABAYYUN_OIDC_ISSUER",
    "TABAYYUN_OIDC_CLIENT_SECRET",
    "TABAYYUN_ADMIN_EMAIL",
    "TABAYYUN_SIGN_IN_METHODS",
    "TABAYYUN_SESSION_IDLE",
)


def test_auth_mode_defaults_by_environment(monkeypatch):
    """oidc in prod, dev elsewhere, unless set (spec 013)."""
    for name in AUTH_ENV:
        monkeypatch.delenv(name, raising=False)
    assert Settings(env="dev").resolved_auth_mode == "dev"
    assert Settings(env="test").resolved_auth_mode == "dev"
    assert Settings(env="prod").resolved_auth_mode == "oidc"
    assert Settings(env="dev", auth_mode="oidc").resolved_auth_mode == "oidc"


def test_prod_refuses_dev_mode_and_missing_oidc_settings(monkeypatch):
    """prod refuses the dev auth mode, and the OIDC login needs its settings."""
    for name in AUTH_ENV:
        monkeypatch.delenv(name, raising=False)
    _prod().require_secrets_in_prod()
    with pytest.raises(RuntimeError, match="TABAYYUN_AUTH_MODE"):
        _prod(auth_mode="dev").require_secrets_in_prod()
    for field, value, name in (
        ("public_url", None, "TABAYYUN_PUBLIC_URL"),
        ("public_url", "http://tabayyun.example.org", "TABAYYUN_PUBLIC_URL"),
        ("public_url", "https://tabayyun.example.org/app", "TABAYYUN_PUBLIC_URL"),
        ("oidc_issuer", None, "TABAYYUN_OIDC_ISSUER"),
        ("oidc_client_secret", None, "TABAYYUN_OIDC_CLIENT_SECRET"),
        ("oidc_client_secret", "change-me", "TABAYYUN_OIDC_CLIENT_SECRET"),
        ("admin_email", None, "TABAYYUN_ADMIN_EMAIL"),
        ("admin_email", "  ", "TABAYYUN_ADMIN_EMAIL"),
    ):
        with pytest.raises(RuntimeError, match=name):
            _prod(**{field: value}).require_secrets_in_prod()


def test_sign_in_methods_and_durations(monkeypatch):
    """Methods are checked and deduplicated; durations accept 12h-style values."""
    for name in AUTH_ENV:
        monkeypatch.delenv(name, raising=False)
    assert Settings().enabled_sign_in_methods == ("google", "github", "passkey")
    methods = Settings(sign_in_methods="passkey, google,passkey").enabled_sign_in_methods
    assert methods == ("passkey", "google")
    for bad in ("", "password", "google,sms"):
        with pytest.raises(ValidationError):
            Settings(sign_in_methods=bad)
    monkeypatch.setenv("TABAYYUN_SESSION_IDLE", "90m")
    s = Settings(session_absolute="7d", passkey_fresh="30s")
    assert (s.session_idle.total_seconds(), s.session_absolute.days, s.passkey_fresh.total_seconds()) == (
        5400,
        7,
        30,
    )


def test_prod_mail_settings():
    """Email off needs nothing; with a host, a real sender and no placeholder password (spec 014)."""
    _prod().require_secrets_in_prod()
    _prod(smtp_host="smtp-relay.gmail.com", smtp_from="Tabayyun <t@example.com>").require_secrets_in_prod()
    for bad in (
        {"smtp_from": None},
        {"smtp_from": "tabayyun"},
        {"smtp_from": "change-me@example.com"},
        {"smtp_from": "t@example.com", "smtp_password": "change-me"},
    ):
        with pytest.raises(RuntimeError, match="TABAYYUN_SMTP"):
            _prod(smtp_host="smtp-relay.gmail.com", **bad).require_secrets_in_prod()


def test_invitation_ttl_accepts_days(monkeypatch):
    monkeypatch.setenv("TABAYYUN_INVITATION_TTL", "7d")
    assert Settings().invitation_ttl.days == 7
    assert Settings(smtp_host=" ").mail_enabled is False


def test_rate_limits_setting(monkeypatch):
    assert Settings().rate_limits is True
    monkeypatch.setenv("TABAYYUN_RATE_LIMITS", "false")
    assert Settings().rate_limits is False


def test_the_file_sources_root_is_absolute_or_unset(monkeypatch):
    """Spec 026: trimmed, empty is unset, a relative path is refused."""
    monkeypatch.setenv("TABAYYUN_FILE_SOURCES_ROOT", "  ")
    assert Settings().files_root is None
    monkeypatch.setenv("TABAYYUN_FILE_SOURCES_ROOT", " /data/files/../files ")
    assert str(Settings().files_root) == "/data/files"
    monkeypatch.setenv("TABAYYUN_FILE_SOURCES_ROOT", "data/files")
    with pytest.raises(ValidationError, match="absolute path"):
        Settings()


def test_suggestion_settings(monkeypatch):
    """Threshold suggestions (spec 039) count 90 days back and need three signals; the env
    vars override, and neither can be less than one."""
    for name in ("TABAYYUN_SUGGESTION_WINDOW_DAYS", "TABAYYUN_SUGGESTION_MIN_SIGNALS"):
        monkeypatch.delenv(name, raising=False)
    s = Settings()
    assert (s.suggestion_window_days, s.suggestion_min_signals) == (90, 3)
    monkeypatch.setenv("TABAYYUN_SUGGESTION_WINDOW_DAYS", "30")
    monkeypatch.setenv("TABAYYUN_SUGGESTION_MIN_SIGNALS", "5")
    s = Settings()
    assert (s.suggestion_window_days, s.suggestion_min_signals) == (30, 5)
    for bad in ({"suggestion_window_days": 0}, {"suggestion_min_signals": 0}):
        with pytest.raises(ValidationError):
            Settings(**bad)


def test_audit_retention_days(monkeypatch):
    """Spec 094: the audit log keeps every event unless a retention is set; a retention is 90
    to 3650 days, so that a mistaken value cannot empty the log (the database function
    refuses the same)."""
    monkeypatch.delenv("TABAYYUN_AUDIT_RETENTION_DAYS", raising=False)
    assert Settings().audit_retention_days == 0
    for days in ("0", "90", "400", "3650"):
        monkeypatch.setenv("TABAYYUN_AUDIT_RETENTION_DAYS", days)
        assert Settings().audit_retention_days == int(days)
    for bad in ("1", "30", "89", "3651", "-1", "forever"):
        monkeypatch.setenv("TABAYYUN_AUDIT_RETENTION_DAYS", bad)
        with pytest.raises(ValidationError):
            Settings()


def test_share_link_durations(monkeypatch):
    """Spec 040: a link without an expiry gets 30 days, none may have more than 365; both
    take the duration forms, and the longest is at least the default and at most ten years."""
    monkeypatch.delenv("TABAYYUN_SHARE_LINK_TTL", raising=False)
    monkeypatch.delenv("TABAYYUN_SHARE_LINK_MAX_TTL", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, share_link_max_ttl="3651d")
    assert Settings(_env_file=None, share_link_max_ttl="3650d").share_link_max_ttl.days == 3650
    s = Settings(_env_file=None)
    assert (s.share_link_ttl.days, s.share_link_max_ttl.days) == (30, 365)
    monkeypatch.setenv("TABAYYUN_SHARE_LINK_TTL", "12h")
    monkeypatch.setenv("TABAYYUN_SHARE_LINK_MAX_TTL", "7d")
    s = Settings(_env_file=None)
    assert (s.share_link_ttl.total_seconds(), s.share_link_max_ttl.days) == (12 * 3600, 7)
    for bad in (
        {"share_link_ttl": "8d", "share_link_max_ttl": "7d"},
        {"share_link_ttl": "0s"},
        {"share_link_max_ttl": "1h"},
    ):
        monkeypatch.delenv("TABAYYUN_SHARE_LINK_TTL", raising=False)
        monkeypatch.delenv("TABAYYUN_SHARE_LINK_MAX_TTL", raising=False)
        with pytest.raises(ValueError):
            Settings(_env_file=None, **bad)
    assert Settings(_env_file=None, share_link_ttl="7d", share_link_max_ttl="7d").share_link_ttl.days == 7


LICENCE_ENV = (
    "TABAYYUN_LICENCE_PUBLIC_KEYS",
    "TABAYYUN_LICENCE_FILE",
    "TABAYYUN_LICENCE",
    "TABAYYUN_LICENCE_GRACE_DAYS",
)


def _licence_key(fill: int = 7) -> str:
    """The base64 of 32 bytes: the shape of a public key, made here."""
    import base64

    return base64.b64encode(bytes([fill]) * 32).decode()


def test_licensing_is_off_by_default(monkeypatch):
    """Spec 095: no public key is the default, and then nothing about a licence is set."""
    for name in LICENCE_ENV:
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None)
    assert (s.licence_public_keys, s.licence_keys) == ("", {})
    assert (s.licence_file, s.licence, s.licence_grace_days) == (None, None, 14)
    # A variable a deployment form leaves blank is unset.
    monkeypatch.setenv("TABAYYUN_LICENCE_PUBLIC_KEYS", "  ")
    monkeypatch.setenv("TABAYYUN_LICENCE_FILE", " ")
    monkeypatch.setenv("TABAYYUN_LICENCE", "")
    s = Settings(_env_file=None)
    assert (s.licence_keys, s.licence_file, s.licence) == ({}, None, None)


def test_licence_public_keys_are_pairs_of_an_id_and_a_32_byte_key(monkeypatch):
    """Spec 095: comma-separated `key_id:base64`; a malformed list fails at start."""
    for name in LICENCE_ENV:
        monkeypatch.delenv(name, raising=False)
    first, second = _licence_key(1), _licence_key(2)
    monkeypatch.setenv("TABAYYUN_LICENCE_PUBLIC_KEYS", f" a-2027:{first} , b.2028:{second},")
    s = Settings(_env_file=None)
    assert s.licence_public_keys == f"a-2027:{first},b.2028:{second}"
    assert s.licence_keys == {"a-2027": bytes([1]) * 32, "b.2028": bytes([2]) * 32}
    import base64

    short = base64.b64encode(b"x" * 31).decode()
    for bad in (
        first,  # no id
        f":{first}",
        f"has space:{first}",
        f"{'k' * 33}:{first}",
        "a:not base64!",
        f"a:{short}",
        f"a:{first},a:{second}",  # the same id twice
        f"a:{first};b:{second}",
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, licence_public_keys=bad)


def test_the_licence_comes_from_a_file_or_from_the_setting_not_both(monkeypatch):
    """Spec 095: both set fails at start; either alone is taken, and the text is not shown
    when the settings are printed."""
    for name in LICENCE_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TABAYYUN_LICENCE_FILE", "/etc/tabayyun/licence.txt")
    assert Settings(_env_file=None).licence_file == "/etc/tabayyun/licence.txt"
    monkeypatch.setenv("TABAYYUN_LICENCE", "TBY1.payload.signature")
    with pytest.raises(ValidationError, match="TABAYYUN_LICENCE_FILE or TABAYYUN_LICENCE, not both"):
        Settings(_env_file=None)
    monkeypatch.delenv("TABAYYUN_LICENCE_FILE")
    s = Settings(_env_file=None)
    assert s.licence is not None and s.licence.get_secret_value() == "TBY1.payload.signature"
    assert "payload" not in repr(s) and "payload" not in str(s.model_dump())
    # Neither needs a key to be configured: without one, licensing is simply off.
    assert s.licence_keys == {}


def test_licence_grace_days(monkeypatch):
    """Spec 095: 0 to 90 days, 14 by default."""
    for name in LICENCE_ENV:
        monkeypatch.delenv(name, raising=False)
    for days in ("0", "14", "90"):
        monkeypatch.setenv("TABAYYUN_LICENCE_GRACE_DAYS", days)
        assert Settings(_env_file=None).licence_grace_days == int(days)
    for bad in ("-1", "91", "two weeks"):
        monkeypatch.setenv("TABAYYUN_LICENCE_GRACE_DAYS", bad)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


def test_a_missing_or_invalid_licence_does_not_stop_the_start(monkeypatch, tmp_path):
    """Spec 095: with a key configured and no usable licence the process starts, in the
    state `missing` or `invalid`, so that an operator can sign in and see why."""
    from tabayyun.licence import Licensing

    for name in LICENCE_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TABAYYUN_LICENCE_PUBLIC_KEYS", f"k:{_licence_key()}")
    assert Licensing.from_settings(Settings(_env_file=None)).status().state == "missing"
    monkeypatch.setenv("TABAYYUN_LICENCE_FILE", str(tmp_path / "absent.txt"))
    assert Licensing.from_settings(Settings(_env_file=None)).status().state == "missing"
    monkeypatch.delenv("TABAYYUN_LICENCE_FILE")
    monkeypatch.setenv("TABAYYUN_LICENCE", "TBY1.e30.c2ln")
    found = Licensing.from_settings(Settings(_env_file=None)).status()
    assert found.state == "invalid" and found.reason == "the field key_id is missing"
    monkeypatch.delenv("TABAYYUN_LICENCE_PUBLIC_KEYS")
    assert Licensing.from_settings(Settings(_env_file=None)).status().state == "off"
