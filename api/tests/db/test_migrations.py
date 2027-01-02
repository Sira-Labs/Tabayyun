import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from tabayyun.db import migrate
from tabayyun.db.models import BOOTSTRAP_USER_ID, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID
from tenancy import app_url

EXPECTED_TABLES = {
    "orgs",
    "workspaces",
    "sources",
    "series",
    "datasets",
    "dataset_series",
    "runs",
    "uploads",
    "findings",
    "metrics",
    "scores",
    "coverage",
    "series_groups",
    "series_group_members",
    # Spec 007.
    "users",
    "org_memberships",
    "workspace_memberships",
    "teams",
    "team_members",
    "workspace_team_roles",
    # Spec 013.
    "user_identities",
    "sessions",
    "login_flows",
    # Spec 014.
    "invitations",
    "audit_events",
    # Spec 015.
    "rate_limits",
    # Spec 021.
    "source_credentials",
    "source_fetches",
    # Spec 026.
    "source_files",
    # Spec 027.
    "check_suites",
    # Spec 028.
    "series_baselines",
    # Spec 029.
    "finding_filters",
    # Spec 031.
    "alert_rules",
    "alert_notifications",
    # Spec 032.
    "score_days",
    # Spec 035.
    "corrections",
    "corrected_ranges",
    # Spec 038.
    "publish_targets",
    "publications",
    "published_samples",
    # Spec 039.
    "threshold_suggestions",
    # Spec 040.
    "shares",
    # Spec 048.
    "reports",
    "report_issues",
    # Spec 059.
    "repair_flows",
    "repair_flow_runs",
    # Spec 087.
    "service_accounts",
    "api_tokens",
    # Spec 088.
    "embed_keys",
    # Spec 089.
    "asset_types",
    # Spec 095.
    "licence_state",
}
HYPERTABLES = {"findings", "metrics", "scores"}
# Spec 042: every member role after migration 0025.
ROLES_0025 = ("member", "input", "output", "interval", "register", "reactive")
# Spec 043: the roles migration 0026 adds.
ROLES_0026 = ("ghi", "dni", "dhi")
# Spec 044: the roles migration 0027 adds.
ROLES_0027 = ("power", "wind_speed")


def _current_revision(url: str) -> str | None:
    """Revision stamped in the database (None before the first migration)."""
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()


def _hypertables(url: str) -> set[str]:
    """Names in timescaledb_information.hypertables, or empty when the extension is absent."""
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            installed = conn.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
            ).scalar()
            if not installed:
                return set()
            rows = conn.execute(text("SELECT hypertable_name FROM timescaledb_information.hypertables"))
            return {r[0] for r in rows}
    finally:
        engine.dispose()


def test_migrate_fresh_and_idempotent(db_url, fresh_schema):
    """An empty database migrates to head with exactly the spec's tables; a second upgrade is a no-op."""
    fresh_schema("auto")
    head = migrate.head_revision()
    assert _current_revision(db_url) == head
    engine = create_engine(db_url)
    try:
        tables = {n for n in inspect(engine).get_table_names() if not n.startswith("procrastinate_")}
        assert tables == EXPECTED_TABLES | {"alembic_version"}
        # Migration 0002 brings the queue schema alongside.
        assert "procrastinate_jobs" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    migrate.upgrade(db_url, "head", timescale="auto")
    assert _current_revision(db_url) == head


def test_models_match_migrations(db_url, fresh_schema):
    """Autogenerate against the migrated schema finds nothing to change."""
    fresh_schema("auto")
    migrate.check(db_url)  # raises AutogenerateError when models and migrations drift


def test_seed_rows_present(db_url, fresh_schema):
    """Migration 0001 seeds the default org and workspace with the fixed ids."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            orgs = conn.execute(text("SELECT id, name FROM orgs")).all()
            workspaces = conn.execute(text("SELECT id, org_id, name, timezone FROM workspaces")).all()
    finally:
        engine.dispose()
    assert orgs == [(DEFAULT_ORG_ID, "default")]
    assert workspaces == [(DEFAULT_WORKSPACE_ID, DEFAULT_ORG_ID, "default", "UTC")]


def test_hypertables_created(db_url, fresh_schema, timescale_available):
    """auto mode converts the three result tables when TimescaleDB is available."""
    if not timescale_available:
        pytest.skip("timescaledb extension not available on this server")
    fresh_schema("auto")
    assert _hypertables(db_url) == HYPERTABLES


def test_hypertables_skipped_when_off(db_url, fresh_schema):
    """off mode never creates hypertables, even on a TimescaleDB server."""
    fresh_schema("off")
    assert _hypertables(db_url) & HYPERTABLES == set()


def test_timescale_on_requires_extension(db_url, fresh_schema, timescale_available):
    """on mode succeeds with the extension and fails cleanly without it."""
    if timescale_available:
        fresh_schema("on")
        assert _hypertables(db_url) == HYPERTABLES
        return
    with pytest.raises(RuntimeError, match="TABAYYUN_TIMESCALE=on"):
        fresh_schema("on")
    assert _current_revision(db_url) is None  # the failed migration left nothing behind


def test_0003_downgrades_and_upgrades(db_url, fresh_schema):
    """Migration 0003 downgrades to 0002 (groups gone, plain dataset FKs) and back cleanly."""
    fresh_schema("auto")

    def fk_rules() -> dict[str, str]:
        engine = create_engine(db_url)
        try:
            with engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT conname, confdeltype FROM pg_constraint WHERE conname IN "
                        "('fk_runs_dataset_id_datasets', 'fk_dataset_series_dataset_id_datasets')"
                    )
                )
                return {r[0]: r[1] for r in rows}
        finally:
            engine.dispose()

    assert fk_rules() == {"fk_runs_dataset_id_datasets": "n", "fk_dataset_series_dataset_id_datasets": "c"}
    migrate.downgrade(db_url, "0002")
    assert _current_revision(db_url) == "0002"
    assert fk_rules() == {"fk_runs_dataset_id_datasets": "a", "fk_dataset_series_dataset_id_datasets": "a"}
    engine = create_engine(db_url)
    try:
        assert "series_groups" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    migrate.upgrade(db_url, "head", timescale="auto")
    assert _current_revision(db_url) == migrate.head_revision()
    migrate.check(db_url)


ORG_X = "00000000-0000-0000-0000-0000000000f1"
# Rows at revision 0003 in a second org, one per table that gains `org_id` in 0004.
SEED_0003 = f"""
INSERT INTO orgs (id, name) VALUES ('{ORG_X}', 'x');
INSERT INTO workspaces (id, org_id, name) VALUES ('00000000-0000-0000-0000-0000000000f2', '{ORG_X}', 'x');
INSERT INTO sources (id, org_id, workspace_id, type, name)
  VALUES ('00000000-0000-0000-0000-0000000000f3', '{ORG_X}', '00000000-0000-0000-0000-0000000000f2',
          'upload', 's');
INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name)
  VALUES ('00000000-0000-0000-0000-0000000000f4', '{ORG_X}', '00000000-0000-0000-0000-0000000000f2',
          '00000000-0000-0000-0000-0000000000f3', 'x', 'x');
INSERT INTO runs (id, org_id, workspace_id, trigger, status)
  VALUES ('00000000-0000-0000-0000-0000000000f5', '{ORG_X}', '00000000-0000-0000-0000-0000000000f2', 'upload',
          'queued');
INSERT INTO uploads (run_id, filename, size_bytes, data)
  VALUES ('00000000-0000-0000-0000-0000000000f5', 'f.csv', 1, 'x');
INSERT INTO metrics (series_id, run_id, check_id, name, ts, value)
  VALUES ('00000000-0000-0000-0000-0000000000f4', '00000000-0000-0000-0000-0000000000f5', 'c', 'm', now(), 1);
INSERT INTO scores (series_id, run_id, method_version, overall, computed_at)
  VALUES ('00000000-0000-0000-0000-0000000000f4', '00000000-0000-0000-0000-0000000000f5', '1', 90, now());
INSERT INTO coverage (series_id, range_start, range_end, rows)
  VALUES ('00000000-0000-0000-0000-0000000000f4', now(), now(), 1);
INSERT INTO datasets (id, org_id, workspace_id, name)
  VALUES ('00000000-0000-0000-0000-0000000000f6', '{ORG_X}', '00000000-0000-0000-0000-0000000000f2', 'd');
INSERT INTO dataset_series (dataset_id, series_id)
  VALUES ('00000000-0000-0000-0000-0000000000f6', '00000000-0000-0000-0000-0000000000f4');
INSERT INTO series_groups (id, org_id, workspace_id, name, kind)
  VALUES ('00000000-0000-0000-0000-0000000000f7', '{ORG_X}', '00000000-0000-0000-0000-0000000000f2', 'g',
          'related');
INSERT INTO series_group_members (group_id, series_id, role, position)
  VALUES ('00000000-0000-0000-0000-0000000000f7', '00000000-0000-0000-0000-0000000000f4', 'member', 0);
"""
BACKFILLED = ("uploads", "metrics", "scores", "coverage", "dataset_series", "series_group_members")


@pytest.mark.parametrize("mode", ["auto", "off"])
def test_0004_backfills_org_ids_and_downgrades(db_url, fresh_schema, mode):
    """Child rows written before 0004 get their parent's org; 0004 downgrades and upgrades cleanly."""
    fresh_schema(mode)
    migrate.downgrade(db_url, "0003", timescale=mode)
    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(SEED_0003)
        migrate.upgrade(db_url, "head", timescale=mode)
        with engine.connect() as conn:
            for table in BACKFILLED:
                orgs = conn.execute(text(f"SELECT DISTINCT org_id::text FROM {table}")).scalars().all()  # noqa: S608
                assert orgs == [ORG_X], table
        migrate.downgrade(db_url, "0003", timescale=mode)
        assert "org_id" not in {c["name"] for c in inspect(engine).get_columns("uploads")}
        assert "users" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    migrate.upgrade(db_url, "head", timescale=mode)
    assert _current_revision(db_url) == migrate.head_revision()
    migrate.check(db_url)


def test_0009_downgrades_keeping_source_jobs(db_url, fresh_schema):
    """0009 adds `params` and `result`; its downgrade drops them and keeps search rows (spec 022)."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    source = "00000000-0000-0000-0000-0000000000e1"
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'synthetic', 'syn')"
                ),
                {"id": source, "org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)},
            )
            conn.execute(
                text(
                    "INSERT INTO source_fetches (id, org_id, workspace_id, source_id, trigger, window_start, "
                    "window_end, params) VALUES (gen_random_uuid(), :org, :ws, :src, 'search', now(), now(), "
                    '\'{"query": "flow"}\')'
                ),
                {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID), "src": source},
            )
        migrate.downgrade(db_url, "0008")
        assert _current_revision(db_url) == "0008"
        columns = {c["name"] for c in inspect(engine).get_columns("source_fetches")}
        assert {"params", "result"}.isdisjoint(columns)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT trigger FROM source_fetches")).scalars().all() == ["search"]
        with pytest.raises(Exception, match="ck_source_fetches_trigger"), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO source_fetches (id, org_id, workspace_id, source_id, trigger, window_start, "
                    "window_end) VALUES (gen_random_uuid(), :org, :ws, :src, 'metadata', now(), now())"
                ),
                {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID), "src": source},
            )
    finally:
        engine.dispose()
    migrate.upgrade(db_url, "head", timescale="auto")
    assert _current_revision(db_url) == migrate.head_revision()
    migrate.check(db_url)


def test_0010_downgrades_keeping_ingest_jobs(db_url, fresh_schema):
    """0010 adds `source_files` and the `ingest` trigger; its downgrade drops the table and keeps
    ingest rows (spec 026)."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    source = "00000000-0000-0000-0000-0000000000e2"
    params = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID), "src": source}
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:src, :org, :ws, 'csv_dir', 'drop')"
                ),
                params,
            )
            conn.execute(
                text(
                    "INSERT INTO source_fetches (id, org_id, workspace_id, source_id, trigger, window_start, "
                    "window_end) VALUES (gen_random_uuid(), :org, :ws, :src, 'ingest', now(), now())"
                ),
                params,
            )
            conn.execute(
                text(
                    "INSERT INTO source_files (id, org_id, workspace_id, source_id, path, size, mtime, "
                    "sha256, status) VALUES (gen_random_uuid(), :org, :ws, :src, 'a.csv', 1, now(), 'x', "
                    "'ingested')"
                ),
                params,
            )
        migrate.downgrade(db_url, "0009")
        assert _current_revision(db_url) == "0009"
        assert "source_files" not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT trigger FROM source_fetches")).scalars().all() == ["ingest"]
        with pytest.raises(Exception, match="ck_source_fetches_trigger"), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO source_fetches (id, org_id, workspace_id, source_id, trigger, window_start, "
                    "window_end) VALUES (gen_random_uuid(), :org, :ws, :src, 'ingest', now(), now())"
                ),
                params,
            )
    finally:
        engine.dispose()
    migrate.upgrade(db_url, "head", timescale="auto")
    assert _current_revision(db_url) == migrate.head_revision()
    migrate.check(db_url)


def test_0011_replaces_the_job_fetch_function_and_downgrades(db_url, fresh_schema):
    """0011 installs Procrastinate 3.11's `procrastinate_fetch_job_v2`; its downgrade puts the
    3.9.0 definition back, and both fetch a queued job."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    source = text("SELECT prosrc FROM pg_proc WHERE proname = 'procrastinate_fetch_job_v2'")
    fetch = text("SELECT id, status FROM procrastinate_fetch_job_v2(ARRAY['q0011']::varchar[], NULL)")
    queue = text(
        "INSERT INTO procrastinate_jobs (queue_name, task_name, lock) "
        "VALUES ('q0011', 't', :lock) RETURNING id"
    )
    try:
        with engine.begin() as conn:
            assert "jobs.lock IS NULL" in conn.execute(source).scalar_one()
            unlocked = conn.execute(queue, {"lock": None}).scalar_one()
            assert conn.execute(fetch).one() == (unlocked, "doing")
        migrate.downgrade(db_url, "0010")
        assert _current_revision(db_url) == "0010"
        with engine.begin() as conn:
            assert "jobs.lock IS NOT NULL" in conn.execute(source).scalar_one()
            # The first job of a lock runs; a second one with the same lock waits behind it.
            first = conn.execute(queue, {"lock": "L"}).scalar_one()
            conn.execute(queue, {"lock": "L"})
            assert conn.execute(fetch).one() == (first, "doing")
            assert conn.execute(fetch).one() == (None, None)
        migrate.upgrade(db_url, "head", timescale="auto")
        with engine.begin() as conn:
            assert "jobs.lock IS NULL" in conn.execute(source).scalar_one()
            assert conn.execute(fetch).one() == (None, None)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0013_can_be_run_again_after_an_interrupted_index_build(db_url, fresh_schema):
    """0013 works outside a transaction, so an interrupted upgrade leaves the database at 0012
    with part of the work done, at worst an invalid index. Running it again completes it."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    state = text(
        "SELECT indisvalid, (SELECT convalidated FROM pg_constraint "
        "WHERE conname = 'fk_runs_suite_id_check_suites') "
        "FROM pg_index JOIN pg_class ON pg_class.oid = indexrelid "
        "WHERE relname = 'ix_runs_suite_id_created_at'"
    )
    try:
        migrate.downgrade(db_url, "0012")
        with engine.connect() as conn:
            assert conn.execute(state).first() is None
        # The build was cancelled: an index of that name exists and is invalid.
        with engine.begin() as conn:
            conn.execute(text("CREATE INDEX ix_runs_suite_id_created_at ON runs (suite_id)"))
            conn.execute(
                text(
                    "UPDATE pg_index SET indisvalid = false "
                    "WHERE indexrelid = 'ix_runs_suite_id_created_at'::regclass"
                )
            )
        migrate.upgrade(db_url, "0013", timescale="auto")
        with engine.connect() as conn:
            assert conn.execute(state).one() == (True, True)
            definition = "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_runs_suite_id_created_at'"
            assert "created_at DESC" in conn.execute(text(definition)).scalar_one()
        # Complete already: stamped back to 0012, the same steps change nothing and do not fail.
        with engine.begin() as conn:
            conn.execute(text("UPDATE alembic_version SET version_num = '0012'"))
        migrate.upgrade(db_url, "0013", timescale="auto")
        with engine.connect() as conn:
            assert conn.execute(state).one() == (True, True)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0012_adds_check_suites_and_downgrades(db_url, fresh_schema):
    """0012 brings `check_suites`, the runs' suite columns and the claim function, which only
    the app role may call; its downgrade removes all three."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    function = text("SELECT count(*) FROM pg_proc WHERE proname = 'tabayyun_claim_due_suites'")

    def run_columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("runs")} & {"suite_id", "checks"}

    try:
        with engine.connect() as conn:
            assert conn.execute(function).scalar_one() == 1
            may_call = (
                "SELECT has_function_privilege(:role, 'tabayyun_claim_due_suites(timestamptz)', 'EXECUTE')"
            )
            assert conn.execute(text(may_call), {"role": "tabayyun_app"}).scalar_one() is True
            assert conn.execute(text(may_call), {"role": "public"}).scalar_one() is False
            policies = text("SELECT policyname FROM pg_policies WHERE tablename = 'check_suites'")
            assert conn.execute(policies).scalars().all() == ["tenant"]
        assert run_columns() == {"suite_id", "checks"}
        # 0012 adds the foreign key unvalidated; 0013 validates it and builds the history index
        # concurrently. Both must be complete at head.
        with engine.connect() as conn:
            validated = (
                "SELECT convalidated FROM pg_constraint WHERE conname = 'fk_runs_suite_id_check_suites'"
            )
            assert conn.execute(text(validated)).scalar_one() is True
            index = (
                "SELECT indisvalid FROM pg_index JOIN pg_class ON pg_class.oid = indexrelid "
                "WHERE relname = 'ix_runs_suite_id_created_at'"
            )
            assert conn.execute(text(index)).scalar_one() is True
        migrate.downgrade(db_url, "0011")
        assert _current_revision(db_url) == "0011"
        assert "check_suites" not in inspect(engine).get_table_names() and run_columns() == set()
        with engine.connect() as conn:
            assert conn.execute(function).scalar_one() == 0
        migrate.upgrade(db_url, "head", timescale="auto")
        assert "check_suites" in inspect(engine).get_table_names() and run_columns() == {"suite_id", "checks"}
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0014_adds_series_baselines_and_downgrades(db_url, fresh_schema):
    """0014 brings `series_baselines` with its policy, `series.baseline_checked_at` and the
    claim function, which only the app role may call; its downgrade removes all three."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    function = text("SELECT count(*) FROM pg_proc WHERE proname = 'tabayyun_claim_series_for_baseline'")
    signature = "tabayyun_claim_series_for_baseline(timestamptz, integer)"

    def series_column() -> bool:
        return "baseline_checked_at" in {c["name"] for c in inspect(engine).get_columns("series")}

    try:
        with engine.connect() as conn:
            assert conn.execute(function).scalar_one() == 1
            may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")
            assert conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar_one() is True
            assert conn.execute(may_call, {"role": "public", "f": signature}).scalar_one() is False
            policies = text("SELECT policyname FROM pg_policies WHERE tablename = 'series_baselines'")
            assert conn.execute(policies).scalars().all() == ["tenant"]
        assert series_column()
        migrate.downgrade(db_url, "0013")
        assert _current_revision(db_url) == "0013"
        assert "series_baselines" not in inspect(engine).get_table_names() and not series_column()
        with engine.connect() as conn:
            assert conn.execute(function).scalar_one() == 0
        migrate.upgrade(db_url, "head", timescale="auto")
        assert "series_baselines" in inspect(engine).get_table_names() and series_column()
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0015_adds_the_triage_columns_and_downgrades(db_url, fresh_schema):
    """0015 brings the findings' triage columns, `finding_filters` with its policy and the
    function that opens expired mutes, which only the app role may call; its downgrade
    removes all three and keeps the findings."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    function = text("SELECT count(*) FROM pg_proc WHERE proname = 'tabayyun_reopen_expired_mutes'")
    signature = "tabayyun_reopen_expired_mutes(timestamptz)"
    triage = {"muted_until", "assignee_id", "feedback", "feedback_at"}

    def finding_columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("findings")} & triage

    try:
        with engine.connect() as conn:
            assert conn.execute(function).scalar_one() == 1
            may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")
            assert conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar_one() is True
            assert conn.execute(may_call, {"role": "public", "f": signature}).scalar_one() is False
            policies = text("SELECT policyname FROM pg_policies WHERE tablename = 'finding_filters'")
            assert conn.execute(policies).scalars().all() == ["tenant"]
        assert finding_columns() == triage
        migrate.downgrade(db_url, "0014")
        assert _current_revision(db_url) == "0014"
        assert "finding_filters" not in inspect(engine).get_table_names() and finding_columns() == set()
        with engine.connect() as conn:
            assert conn.execute(function).scalar_one() == 0
        migrate.upgrade(db_url, "head", timescale="auto")
        assert "finding_filters" in inspect(engine).get_table_names() and finding_columns() == triage
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0016_replaces_the_reaper_and_downgrades(db_url, fresh_schema):
    """0016 makes the reaper publish `run.completed`; only the app role may still call it, and
    its downgrade puts the silent version back."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    source = text("SELECT prosrc FROM pg_proc WHERE proname = 'tabayyun_reap_stale_runs'")
    signature = "tabayyun_reap_stale_runs(interval)"
    # At head the function takes a second argument (0044, spec 091): another signature.
    at_head = "tabayyun_reap_stale_runs(interval, interval)"
    may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")

    def check_grants(conn, signature: str = signature) -> None:
        assert conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar_one() is True
        assert conn.execute(may_call, {"role": "public", "f": signature}).scalar_one() is False

    try:
        with engine.connect() as conn:
            assert "pg_notify('tabayyun_events'" in conn.execute(source).scalar_one()
            check_grants(conn, at_head)
        migrate.downgrade(db_url, "0015")
        assert _current_revision(db_url) == "0015"
        with engine.connect() as conn:
            assert "pg_notify" not in conn.execute(source).scalar_one()
            check_grants(conn)
        migrate.upgrade(db_url, "head", timescale="auto")
        with engine.connect() as conn:
            assert "pg_notify('tabayyun_events'" in conn.execute(source).scalar_one()
            check_grants(conn, at_head)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0017_adds_the_alert_tables_and_downgrades(db_url, fresh_schema):
    """0017 brings `alert_rules` and `alert_notifications`, each with the tenant policy, the
    runs' evaluation mark and the function that requeues stuck notifications, which only the
    app role may call; its downgrade removes all of them."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tables = {"alert_rules", "alert_notifications"}
    policies = text(
        "SELECT tablename FROM pg_policies WHERE policyname = 'tenant' AND tablename LIKE 'alert\\_%'"
    )

    function = text("SELECT count(*) FROM pg_proc WHERE proname = 'tabayyun_requeue_stuck_alerts'")
    signature = "tabayyun_requeue_stuck_alerts(timestamptz)"
    may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")

    def present() -> set[str]:
        return set(inspect(engine).get_table_names()) & tables

    def run_columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("runs")} & {"alerts_evaluated_at"}

    try:
        with engine.connect() as conn:
            assert set(conn.execute(policies).scalars()) == tables
        indexes = {i["name"] for i in inspect(engine).get_indexes("alert_notifications")}
        assert "ix_alert_notifications_rule_id_created_at" in indexes
        migrate.downgrade(db_url, "0016")
        assert _current_revision(db_url) == "0016" and present() == set() and run_columns() == set()
        with engine.connect() as conn:
            assert conn.execute(function).scalar_one() == 0
        migrate.upgrade(db_url, "head", timescale="auto")
        assert present() == tables and run_columns() == {"alerts_evaluated_at"}
        with engine.connect() as conn:
            assert conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar_one() is True
            assert conn.execute(may_call, {"role": "public", "f": signature}).scalar_one() is False
        with engine.connect() as conn:
            assert set(conn.execute(policies).scalars()) == tables
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0018_adds_score_days_filled_from_scores_and_downgrades(db_url, fresh_schema):
    """0018 brings `score_days` with the tenant policy, filled with the newest score of each
    series and day, and the findings index; its downgrade removes both and keeps the scores."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    migrate.downgrade(db_url, "0017")
    seed = """
        INSERT INTO sources (id, org_id, workspace_id, type, name)
        SELECT '00000000-0000-0000-0000-00000000e001', o.id, w.id, 'upload', 'u' FROM orgs o
          JOIN workspaces w ON w.org_id = o.id LIMIT 1;
        INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name)
        SELECT '00000000-0000-0000-0000-00000000e002', org_id, workspace_id, id, 'x', 'x' FROM sources
         WHERE id = '00000000-0000-0000-0000-00000000e001';
        INSERT INTO runs (id, org_id, workspace_id, trigger, status)
        SELECT '00000000-0000-0000-0000-00000000e003', org_id, workspace_id, 'upload', 'succeeded' FROM series
         WHERE id = '00000000-0000-0000-0000-00000000e002';
        INSERT INTO scores (org_id, series_id, run_id, layer, method_version, overall, dimensions,
                            n_findings, computed_at)
        SELECT org_id, id, '00000000-0000-0000-0000-00000000e003', 'raw', 'v1', v.overall,
               CAST(v.dimensions AS jsonb), v.n, CAST(v.at AS timestamptz)
          FROM series,
               (VALUES (80.0, '{"completeness": 70.5}', 2, '2026-11-01T08:00:00+00:00'),
                       (60.0, '{"completeness": 50.0, "validity": 90}', 5, '2026-11-01T23:30:00+00:00'),
                       (95.0, '{}', 0, '2026-11-02T00:30:00+00:00')) AS v(overall, dimensions, n, at)
         WHERE id = '00000000-0000-0000-0000-00000000e002';
    """
    days = text(
        "SELECT day::text, overall, completeness, validity, n_findings, workspace_id IS NOT NULL "
        "FROM score_days ORDER BY day"
    )
    try:
        assert "score_days" not in inspect(engine).get_table_names()
        with engine.begin() as conn:
            conn.execute(text(seed))
        migrate.upgrade(db_url, "head", timescale="auto")
        with engine.connect() as conn:
            assert [tuple(r) for r in conn.execute(days)] == [
                ("2026-11-01", 60.0, 50.0, 90.0, 5, True),
                ("2026-11-02", 95.0, None, None, 0, True),
            ]
            policies = text("SELECT policyname FROM pg_policies WHERE tablename = 'score_days'")
            assert conn.execute(policies).scalars().all() == ["tenant"]
        indexes = {i["name"] for i in inspect(engine).get_indexes("findings")}
        assert "ix_findings_workspace_id_created_at" in indexes
        assert "ix_score_days_workspace_id_layer_day" in {
            i["name"] for i in inspect(engine).get_indexes("score_days")
        }
        migrate.downgrade(db_url, "0017")
        assert _current_revision(db_url) == "0017" and "score_days" not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM scores")).scalar_one() == 3
        migrate.upgrade(db_url, "head", timescale="auto")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM score_days")).scalar_one() == 2
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0022_adds_the_publish_tables_and_downgrades(db_url, fresh_schema):
    """0022 brings `publish_targets`, `publications` and `published_samples`, each with the
    tenant policy and each of the app role's four DML privileges, the unique folder of a
    Parquet target, the publications' index and the samples' key; its
    downgrade removes the three and nothing else."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tables = {"publish_targets", "publications", "published_samples"}
    policies = text(
        "SELECT tablename FROM pg_policies WHERE policyname = 'tenant' AND tablename LIKE 'publi%'"
    )
    secured = text("SELECT relname FROM pg_class WHERE relrowsecurity AND relname LIKE 'publi%'")
    # One privilege at a time: a list is true when the role has any of them.
    may = text("SELECT has_table_privilege('tabayyun_app', :t, :p)")
    folder_index = text(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_publish_targets_workspace_id_folder'"
    )

    def present() -> set[str]:
        return set(inspect(engine).get_table_names()) & tables

    try:
        with engine.connect() as conn:
            assert set(conn.execute(policies).scalars()) == tables
            assert set(conn.execute(secured).scalars()) == tables
            for table in sorted(tables):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    granted = conn.execute(may, {"t": table, "p": privilege}).scalar_one()
                    assert granted is True, (table, privilege)
            # A folder belongs to one Parquet target of a workspace.
            definition = conn.execute(folder_index).scalar_one()
            assert definition.startswith("CREATE UNIQUE INDEX")
            assert "workspace_id" in definition and "config ->> 'folder'" in definition
            assert "WHERE (type = 'parquet'::text)" in definition
        indexes = {i["name"] for i in inspect(engine).get_indexes("publications")}
        assert "ix_publications_series_id_created_at" in indexes
        key = inspect(engine).get_pk_constraint("published_samples")["constrained_columns"]
        assert key == ["target_id", "series_id", "ts_ns"]
        unique = inspect(engine).get_unique_constraints("publish_targets")
        assert [u["column_names"] for u in unique] == [["workspace_id", "name"]]
        migrate.downgrade(db_url, "0021")
        assert _current_revision(db_url) == "0021" and present() == set()
        assert "corrections" in inspect(engine).get_table_names()
        migrate.upgrade(db_url, "head", timescale="auto")
        assert present() == tables
        with engine.connect() as conn:
            assert set(conn.execute(policies).scalars()) == tables
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0023_adds_threshold_suggestions_and_downgrades(db_url, fresh_schema):
    """0023 brings `threshold_suggestions` with the tenant policy, each of the app role's four
    DML privileges, the unique index of open suggestions and the workspace index, and the
    function that names the orgs with feedback, which only the app role may call; its
    downgrade removes the table and the function and nothing else."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    table = "threshold_suggestions"
    signature = "tabayyun_orgs_with_feedback(timestamptz)"
    function = text(
        "SELECT prosecdef, proretset, proconfig FROM pg_proc WHERE proname = 'tabayyun_orgs_with_feedback'"
    )
    policies = text("SELECT policyname FROM pg_policies WHERE tablename = 'threshold_suggestions'")
    secured = text("SELECT relrowsecurity FROM pg_class WHERE relname = 'threshold_suggestions'")
    # One privilege at a time: a list is true when the role has any of them.
    may = text("SELECT has_table_privilege('tabayyun_app', :t, :p)")
    may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")
    open_index = text(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_threshold_suggestions_series_id_check_id_open'"
    )

    def present() -> bool:
        return table in inspect(engine).get_table_names()

    try:
        with engine.connect() as conn:
            assert conn.execute(policies).scalars().all() == ["tenant"]
            assert conn.execute(secured).scalar_one() is True
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert conn.execute(may, {"t": table, "p": privilege}).scalar_one() is True, privilege
            # One open suggestion per series and check.
            definition = conn.execute(open_index).scalar_one()
            assert definition.startswith("CREATE UNIQUE INDEX")
            assert "(series_id, check_id)" in definition and "WHERE (status = 'open'::text)" in definition
            # The function runs as its owner with a fixed search path, and returns a set.
            [(definer, returns_set, config)] = conn.execute(function).all()
            assert (definer, returns_set, config) == (True, True, ["search_path=public, pg_temp"])
            assert conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar_one() is True
            assert conn.execute(may_call, {"role": "public", "f": signature}).scalar_one() is False
            assert conn.execute(text("SELECT count(*) FROM tabayyun_orgs_with_feedback(now())")).scalar() == 0
        indexes = {i["name"]: i["column_names"] for i in inspect(engine).get_indexes(table)}
        assert indexes["ix_threshold_suggestions_workspace_id_status_created_at"] == [
            "workspace_id",
            "status",
            "created_at",
        ]
        columns = {c["name"]: c["nullable"] for c in inspect(engine).get_columns(table)}
        assert {name for name, nullable in columns.items() if nullable} == {
            "param",
            "current_value",
            "suggested_value",
            "decided_by",
            "decided_at",
            "decision_note",
            # The schema is at head: these two come with 0040 (spec 086).
            "suite_id",
            "effect",
        }
        checks = {c["name"] for c in inspect(engine).get_check_constraints(table)}
        assert checks == {"ck_threshold_suggestions_direction", "ck_threshold_suggestions_status"}
        cascades = {
            fk["constrained_columns"][0]: fk["options"].get("ondelete")
            for fk in inspect(engine).get_foreign_keys(table)
        }
        assert cascades == {
            "org_id": None,
            "workspace_id": None,
            "series_id": "CASCADE",
            "decided_by": "SET NULL",
            "suite_id": "SET NULL",
        }
        migrate.downgrade(db_url, "0022")
        assert _current_revision(db_url) == "0022" and not present()
        with engine.connect() as conn:
            assert conn.execute(function).all() == []
        assert "publish_targets" in inspect(engine).get_table_names()
        migrate.upgrade(db_url, "head", timescale="auto")
        assert present()
        with engine.connect() as conn:
            assert conn.execute(policies).scalars().all() == ["tenant"]
            assert len(conn.execute(function).all()) == 1
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0024_adds_shares_and_downgrades(db_url, fresh_schema):
    """0024 brings `shares` with the tenant policy, each of the app role's four DML privileges,
    its checks and indexes (the live-grant index with nulls not distinct), the workspace switch
    for links, and the two functions, which run as their owner with a fixed search path and
    which only the app role may call; its downgrade removes all of it and nothing else."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    table = "shares"
    signatures = {
        "tabayyun_share_by_token": "tabayyun_share_by_token(bytea)",
        "tabayyun_expire_shares": "tabayyun_expire_shares(timestamptz)",
    }
    functions = text(
        "SELECT proname, prosecdef, proretset, provolatile, proconfig FROM pg_proc "
        "WHERE proname IN ('tabayyun_share_by_token', 'tabayyun_expire_shares') ORDER BY proname"
    )
    policies = text("SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = 'shares'")
    secured = text("SELECT relrowsecurity FROM pg_class WHERE relname = 'shares'")
    # One privilege at a time: a list is true when the role has any of them.
    may = text("SELECT has_table_privilege('tabayyun_app', :t, :p)")
    may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")
    index_of = text("SELECT indexdef FROM pg_indexes WHERE indexname = :name")
    switch = text(
        "SELECT is_nullable, column_default, data_type FROM information_schema.columns "
        "WHERE table_name = 'workspaces' AND column_name = 'public_links'"
    )

    def present() -> bool:
        return table in inspect(engine).get_table_names()

    try:
        with engine.connect() as conn:
            [(name, command, using, check)] = conn.execute(policies).all()
            assert (name, command) == ("tenant", "ALL")
            assert "org_id" in using and "app.org_id" in using and using == check
            assert conn.execute(secured).scalar_one() is True
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert conn.execute(may, {"t": table, "p": privilege}).scalar_one() is True, privilege
            # A token hash names one share.
            by_hash = conn.execute(index_of, {"name": "uq_shares_token_hash"}).scalar_one()
            assert by_hash.startswith("CREATE UNIQUE INDEX")
            assert "(token_hash)" in by_hash and "WHERE (token_hash IS NOT NULL)" in by_hash
            # One live grant per subject and resource of a workspace; a null resource id (a
            # findings or overview share) counts as a value.
            live = conn.execute(index_of, {"name": "uq_shares_live_grant"}).scalar_one()
            assert live.startswith("CREATE UNIQUE INDEX")
            assert "(workspace_id, resource_type, resource_id, subject_type, subject_id)" in live
            assert "NULLS NOT DISTINCT" in live
            assert "WHERE ((ended_at IS NULL) AND (subject_type <> 'link'::text))" in live
            by_subject = conn.execute(index_of, {"name": "ix_shares_subject_type_subject_id"}).scalar_one()
            assert "(subject_type, subject_id)" in by_subject and "WHERE (ended_at IS NULL)" in by_subject
            assert "UNIQUE" not in by_subject
            # Both functions run as their owner with a fixed search path; the lookup returns
            # a set and does not write, the job's function writes.
            assert conn.execute(functions).all() == [
                ("tabayyun_expire_shares", True, False, "v", ["search_path=public, pg_temp"]),
                ("tabayyun_share_by_token", True, True, "s", ["search_path=public, pg_temp"]),
            ]
            for signature in signatures.values():
                assert conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar_one() is True
                assert conn.execute(may_call, {"role": "public", "f": signature}).scalar_one() is False
            columns = conn.execute(text("SELECT * FROM tabayyun_share_by_token(:h)"), {"h": b"\x00" * 32})
            assert list(columns.keys()) == ["id", "org_id"] and columns.all() == []
            assert conn.execute(text("SELECT tabayyun_expire_shares(now())")).scalar() == 0
            # Links are on in every workspace that existed.
            assert conn.execute(switch).all() == [("NO", "true", "boolean")]
            assert conn.execute(text("SELECT public_links FROM workspaces")).scalars().all() == [True]
        indexes = {i["name"]: i["column_names"] for i in inspect(engine).get_indexes(table)}
        assert indexes["ix_shares_workspace_id_created_at"] == ["workspace_id", "created_at"]
        assert set(indexes) == {
            "uq_shares_token_hash",
            "uq_shares_live_grant",
            "ix_shares_workspace_id_created_at",
            "ix_shares_subject_type_subject_id",
        }
        columns = {c["name"]: c["nullable"] for c in inspect(engine).get_columns(table)}
        assert {name for name, nullable in columns.items() if nullable} == {
            "resource_id",
            "subject_id",
            "label",
            "expires_at",
            "token_hash",
            "password_hash",
            "last_viewed_at",
            "created_by",
            "ended_at",
            "ended_reason",
        }
        assert set(columns) - {name for name, nullable in columns.items() if nullable} == {
            "id",
            "org_id",
            "workspace_id",
            "resource_type",
            "subject_type",
            "role",
            "scope",
            "view_count",
            "created_at",
            "updated_at",
        }
        checks = {c["name"] for c in inspect(engine).get_check_constraints(table)}
        assert checks == {
            "ck_shares_resource_type",
            "ck_shares_resource",
            "ck_shares_subject_type",
            "ck_shares_subject",
            "ck_shares_role",
            "ck_shares_label",
            "ck_shares_link_expires",
            "ck_shares_ended_reason",
            "ck_shares_ended",
            "ck_shares_hashes",
            "ck_shares_link_token",
        }
        cascades = {
            fk["constrained_columns"][0]: fk["options"].get("ondelete")
            for fk in inspect(engine).get_foreign_keys(table)
        }
        assert cascades == {"org_id": None, "workspace_id": None, "created_by": "SET NULL"}
        # The checks hold what the code relies on: rows the service would never write.
        base = {
            "id": None,
            "org": DEFAULT_ORG_ID,
            "ws": DEFAULT_WORKSPACE_ID,
            "resource_type": "overview",
            "resource_id": None,
            "subject_type": "link",
            "subject_id": None,
            "role": "viewer",
            "label": None,
            "expires_at": datetime(2030, 1, 1, tzinfo=UTC),
            "token_hash": b"\x01" * 32,
            "password_hash": None,
            "ended_at": None,
            "ended_reason": None,
        }
        insert = text(
            "INSERT INTO shares (id, org_id, workspace_id, resource_type, resource_id, subject_type, "
            "subject_id, role, label, expires_at, token_hash, password_hash, ended_at, ended_reason) "
            "VALUES (gen_random_uuid(), :org, :ws, :resource_type, :resource_id, :subject_type, "
            ":subject_id, :role, :label, :expires_at, :token_hash, :password_hash, :ended_at, :ended_reason)"
        )
        some_id = DEFAULT_WORKSPACE_ID
        ended = {"ended_at": datetime(2026, 1, 1, tzinfo=UTC), "ended_reason": "revoked"}
        refused = {
            "ck_shares_resource_type": {"resource_type": "dataset"},
            "ck_shares_resource": {"resource_id": some_id},
            "ck_shares_subject_type": {"subject_type": "org", "subject_id": some_id, "token_hash": None},
            "ck_shares_subject": {"subject_id": some_id},
            "ck_shares_role": {"role": "admin"},
            "ck_shares_label": {"label": "x" * 121},
            "ck_shares_link_expires": {"expires_at": None},
            "ck_shares_ended_reason": {**ended, "ended_reason": "deleted", "token_hash": None},
            "ck_shares_ended": {"ended_at": ended["ended_at"], "token_hash": None},
            # An ended share keeps no hash, a grant has none, a live link has its token's.
            "ck_shares_hashes": ended,
            "ck_shares_link_token": {"token_hash": None},
            "uq_shares_token_hash": {},
        }
        with engine.connect() as conn:
            conn.execute(insert, base)
            conn.commit()
            for constraint, changes in refused.items():
                with pytest.raises(IntegrityError, match=constraint):
                    conn.execute(insert, base | changes)
                conn.rollback()
            for changes in (
                {**ended, "token_hash": None, "password_hash": "scrypt$x"},
                {"subject_type": "user", "subject_id": some_id, "expires_at": None},
                {"subject_type": "user", "subject_id": some_id, "token_hash": None, "password_hash": "x"},
            ):
                with pytest.raises(IntegrityError, match="ck_shares_hashes"):
                    conn.execute(insert, base | changes)
                conn.rollback()
            # Two live grants of one subject for the overview: the null resource id is a value.
            grant = base | {"subject_type": "user", "subject_id": some_id, "token_hash": None}
            conn.execute(insert, grant | {"expires_at": None})
            with pytest.raises(IntegrityError, match="uq_shares_live_grant"):
                conn.execute(insert, grant)
            conn.rollback()
        migrate.downgrade(db_url, "0023")
        assert _current_revision(db_url) == "0023" and not present()
        with engine.connect() as conn:
            assert conn.execute(functions).all() == []
            assert conn.execute(switch).all() == []
        assert "threshold_suggestions" in inspect(engine).get_table_names()
        migrate.upgrade(db_url, "head", timescale="auto")
        assert present()
        with engine.connect() as conn:
            assert [p[0] for p in conn.execute(policies).all()] == ["tenant"]
            assert len(conn.execute(functions).all()) == 2
            assert conn.execute(switch).all() == [("NO", "true", "boolean")]
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0025_takes_metering_groups_and_refuses_to_downgrade_while_they_exist(db_url, fresh_schema):
    """0025 lets `series_groups.kind` be `metering` and a member's role `interval`, `register`
    or `reactive`, and still refuses other values. Its downgrade refuses, naming what is in the
    way, while a metering group or a member with one of those roles exists, and leaves the
    schema at 0025; without them it restores the checks of 0003. A downgrade that ends below
    0003 drops the tables anyway and is not refused."""
    fresh_schema("auto")
    # The schema as 0025 leaves it: later migrations change the same two checks (0026, 0027).
    migrate.downgrade(db_url, "0025")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, meter, plain = (f"00000000-0000-0000-0000-00000000250{i}" for i in (1, 2, 3))
    series = {role: f"00000000-0000-0000-0000-0000000025a{i}" for i, role in enumerate(ROLES_0025)}
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def checks() -> dict[str, str]:
        found = {}
        for table in ("series_groups", "series_group_members"):
            found.update({c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints(table)})
        return found

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'meters')"
                ),
                {"id": source, **tenant},
            )
            for role, sid in series.items():
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": role, **tenant},
                )
            conn.execute(group, {"id": meter, "name": "Meter 7", "kind": "metering", **tenant})
            for position, role in enumerate(("interval", "register", "reactive")):
                conn.execute(
                    member,
                    {"group": meter, "series": series[role], "role": role, "position": position, **tenant},
                )
        assert set(checks()) == {"ck_series_groups_kind", "ck_series_group_members_role"}
        assert all(word in checks()["ck_series_groups_kind"] for word in ("balance", "metering"))
        assert all(word in checks()["ck_series_group_members_role"] for word in ROLES_0025)
        # Other values are refused as before.
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(group, {"id": plain, "name": "X", "kind": "meter", **tenant})
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member, {"group": meter, "series": series["member"], "role": "meter", "position": 3, **tenant}
            )

        in_the_way = r"1 metering group\(s\) and 3 member\(s\) with a metering role"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0024")
        assert _current_revision(db_url) == "0025"
        assert "metering" in checks()["ck_series_groups_kind"]
        # A member with a metering role in a group of another kind is in the way too (the
        # service does not write one; the old check could not hold it).
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM series_groups WHERE id = :id"), {"id": meter})
            conn.execute(group, {"id": plain, "name": "Pair", "kind": "related", **tenant})
            conn.execute(
                member,
                {"group": plain, "series": series["member"], "role": "member", "position": 0, **tenant},
            )
            conn.execute(
                member,
                {"group": plain, "series": series["register"], "role": "register", "position": 1, **tenant},
            )
        with pytest.raises(RuntimeError, match=r"0 metering group\(s\) and 1 member\(s\)"):
            migrate.downgrade(db_url, "0024")
        assert _current_revision(db_url) == "0025"
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE series_group_members SET role = 'member' WHERE group_id = :id"), {"id": plain}
            )

        migrate.downgrade(db_url, "0024")
        assert _current_revision(db_url) == "0024"
        assert "metering" not in checks()["ck_series_groups_kind"]
        assert "interval" not in checks()["ck_series_group_members_role"]
        with engine.connect() as conn:
            kept = conn.execute(text("SELECT role FROM series_group_members ORDER BY position")).scalars()
            assert kept.all() == ["member", "member"]
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(group, {"id": meter, "name": "Meter 7", "kind": "metering", **tenant})
        migrate.upgrade(db_url, "head", timescale="auto")
        migrate.check(db_url)
        with engine.begin() as conn:
            conn.execute(group, {"id": meter, "name": "Meter 7", "kind": "metering", **tenant})
        # The tables go with 0003: the metering group does not stop a downgrade past it, also
        # when the target is relative (`-25` from 0027 ends at 0002). One step less ends at
        # 0003, where the tables remain: refused.
        steps = int(migrate.head_revision()) - 2
        with pytest.raises(RuntimeError, match=r"1 metering group\(s\)"):
            migrate.downgrade(db_url, f"-{steps - 1}")
        assert _current_revision(db_url) == "0025"
        migrate.upgrade(db_url, "head", timescale="auto")
        migrate.downgrade(db_url, f"-{steps}")
        assert _current_revision(db_url) == "0002"
        assert "series_groups" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0026_takes_irradiance_groups_and_refuses_to_downgrade_while_they_exist(db_url, fresh_schema):
    """0026 lets `series_groups.kind` be `irradiance` and a member's role `ghi`, `dni` or `dhi`,
    and still refuses other values. Its downgrade refuses, naming what is in the way, while an
    irradiance group or a member with one of those roles exists, and leaves the schema at 0026;
    without them it restores the checks of 0025, which keep metering groups. A downgrade that
    ends below 0003 drops the tables anyway and is not refused."""
    fresh_schema("auto")
    # The schema as 0026 leaves it: a later migration changes the same two checks (0027).
    migrate.downgrade(db_url, "0026")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, site, plain, meter = (f"00000000-0000-0000-0000-00000000260{i}" for i in (1, 2, 3, 4))
    roles = (*ROLES_0025, *ROLES_0026)
    series = {role: f"00000000-0000-0000-0000-0000000026a{i}" for i, role in enumerate(roles)}
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def checks() -> dict[str, str]:
        found = {}
        for table in ("series_groups", "series_group_members"):
            found.update({c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints(table)})
        return found

    try:
        assert _current_revision(db_url) == "0026"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'sites')"
                ),
                {"id": source, **tenant},
            )
            for role, sid in series.items():
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": role, **tenant},
                )
            conn.execute(group, {"id": site, "name": "Site 3", "kind": "irradiance", **tenant})
            for position, role in enumerate(ROLES_0026):
                conn.execute(
                    member,
                    {"group": site, "series": series[role], "role": role, "position": position, **tenant},
                )
            # A metering group, which 0025 brought, stays through all of this.
            conn.execute(group, {"id": meter, "name": "Meter 7", "kind": "metering", **tenant})
            for position, role in enumerate(("interval", "register")):
                conn.execute(
                    member,
                    {"group": meter, "series": series[role], "role": role, "position": position, **tenant},
                )
        assert set(checks()) == {"ck_series_groups_kind", "ck_series_group_members_role"}
        assert all(word in checks()["ck_series_groups_kind"] for word in ("metering", "irradiance"))
        assert all(word in checks()["ck_series_group_members_role"] for word in roles)
        # Other values are refused as before.
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(group, {"id": plain, "name": "X", "kind": "solar", **tenant})
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member, {"group": site, "series": series["member"], "role": "poa", "position": 3, **tenant}
            )

        in_the_way = r"1 irradiance group\(s\) and 3 member\(s\) with an irradiance role"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0025")
        assert _current_revision(db_url) == "0026"
        assert "irradiance" in checks()["ck_series_groups_kind"]
        # A member with an irradiance role in a group of another kind is in the way too (the
        # service does not write one; the old check could not hold it).
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM series_groups WHERE id = :id"), {"id": site})
            conn.execute(group, {"id": plain, "name": "Pair", "kind": "related", **tenant})
            conn.execute(
                member,
                {"group": plain, "series": series["member"], "role": "member", "position": 0, **tenant},
            )
            conn.execute(
                member, {"group": plain, "series": series["dhi"], "role": "dhi", "position": 1, **tenant}
            )
        with pytest.raises(RuntimeError, match=r"0 irradiance group\(s\) and 1 member\(s\)"):
            migrate.downgrade(db_url, "0025")
        assert _current_revision(db_url) == "0026"
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE series_group_members SET role = 'member' WHERE group_id = :id"), {"id": plain}
            )

        migrate.downgrade(db_url, "0025")
        assert _current_revision(db_url) == "0025"
        assert "irradiance" not in checks()["ck_series_groups_kind"]
        assert "metering" in checks()["ck_series_groups_kind"]
        assert not any(word in checks()["ck_series_group_members_role"] for word in ROLES_0026)
        assert all(word in checks()["ck_series_group_members_role"] for word in ROLES_0025)
        with engine.connect() as conn:
            kept = conn.execute(
                text("SELECT role FROM series_group_members ORDER BY group_id, position")
            ).scalars()
            assert kept.all() == ["member", "member", "interval", "register"]
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(group, {"id": site, "name": "Site 3", "kind": "irradiance", **tenant})
        migrate.upgrade(db_url, "head", timescale="auto")
        migrate.check(db_url)
        with engine.begin() as conn:
            conn.execute(group, {"id": site, "name": "Site 3", "kind": "irradiance", **tenant})
            conn.execute(
                member, {"group": site, "series": series["ghi"], "role": "ghi", "position": 0, **tenant}
            )
            # Without a metering group 0025's downgrade is the next to meet the irradiance group.
            conn.execute(text("DELETE FROM series_groups WHERE id = :id"), {"id": meter})
        # The tables go with 0003: the irradiance group stops no downgrade past it, in 0026 or
        # 0025, also when the target is relative. A relative target that leaves the tables is
        # refused like an absolute one: the migrations after 0026 have nothing in their way and
        # step down, 0026 refuses.
        steps = int(migrate.head_revision()) - 2
        above = int(migrate.head_revision()) - 26
        for target in (f"-{above + 1}", f"head-{steps - 1}", f"-{steps - 1}"):
            with pytest.raises(RuntimeError, match=r"1 irradiance group\(s\) and 1 member\(s\)"):
                migrate.downgrade(db_url, target)
            assert _current_revision(db_url) == "0026"
            migrate.upgrade(db_url, "head", timescale="auto")
        migrate.downgrade(db_url, f"head-{steps}")
        assert _current_revision(db_url) == "0002"
        assert "series_groups" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0027_takes_turbine_groups_and_refuses_to_downgrade_while_they_exist(db_url, fresh_schema):
    """0027 lets `series_groups.kind` be `turbine` and a member's role `power` or `wind_speed`,
    and still refuses other values. Its downgrade refuses, naming what is in the way, while a
    turbine group or a member with one of those roles exists, and leaves the schema at 0027;
    without them it restores the checks of 0026, which keep metering and irradiance groups. A
    downgrade that ends below 0003 drops the tables anyway and is not refused, also when its
    target is relative."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, turbine, plain, meter, site = (f"00000000-0000-0000-0000-00000000270{i}" for i in (1, 2, 3, 4, 5))
    roles = (*ROLES_0025, *ROLES_0026, *ROLES_0027)
    series = {role: f"00000000-0000-0000-0000-00000027a{i:03d}" for i, role in enumerate(roles)}
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def checks() -> dict[str, str]:
        found = {}
        for table in ("series_groups", "series_group_members"):
            found.update({c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints(table)})
        return found

    def add(conn, group_id: str, name: str, kind: str, member_roles: tuple[str, ...]) -> None:
        conn.execute(group, {"id": group_id, "name": name, "kind": kind, **tenant})
        for position, role in enumerate(member_roles):
            conn.execute(
                member,
                {"group": group_id, "series": series[role], "role": role, "position": position, **tenant},
            )

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        # The migrations after 0027 have nothing in the way of their downgrade: a downgrade
        # that 0027 refuses leaves the schema at 0027.
        above = int(migrate.head_revision()) - 27
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'turbines')"
                ),
                {"id": source, **tenant},
            )
            for role, sid in series.items():
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": role, **tenant},
                )
            add(conn, turbine, "WT 1", "turbine", ROLES_0027)
            # A metering and an irradiance group, which 0025 and 0026 brought, stay through all of this.
            add(conn, meter, "Meter 7", "metering", ("interval", "register"))
            add(conn, site, "Site 3", "irradiance", ("ghi", "dhi"))
        assert set(checks()) == {"ck_series_groups_kind", "ck_series_group_members_role"}
        kinds = ("metering", "irradiance", "turbine")
        assert all(word in checks()["ck_series_groups_kind"] for word in kinds)
        assert all(word in checks()["ck_series_group_members_role"] for word in roles)
        # Other values are refused as before.
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(group, {"id": plain, "name": "X", "kind": "windfarm", **tenant})
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member,
                {"group": turbine, "series": series["member"], "role": "rotor", "position": 2, **tenant},
            )

        in_the_way = r"1 turbine group\(s\) and 2 member\(s\) with a turbine role"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0026")
        assert _current_revision(db_url) == "0027"
        assert "turbine" in checks()["ck_series_groups_kind"]
        # A member with a turbine role in a group of another kind is in the way too (the
        # service does not write one; the old check could not hold it).
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM series_groups WHERE id = :id"), {"id": turbine})
            conn.execute(group, {"id": plain, "name": "Pair", "kind": "related", **tenant})
            conn.execute(
                member,
                {"group": plain, "series": series["member"], "role": "member", "position": 0, **tenant},
            )
            conn.execute(
                member,
                {
                    "group": plain,
                    "series": series["wind_speed"],
                    "role": "wind_speed",
                    "position": 1,
                    **tenant,
                },
            )
        for target in ("0026", "-1", f"head-{above + 1}"):
            with pytest.raises(RuntimeError, match=r"0 turbine group\(s\) and 1 member\(s\)"):
                migrate.downgrade(db_url, target)
            assert _current_revision(db_url) == "0027"
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE series_group_members SET role = 'member' WHERE group_id = :id"), {"id": plain}
            )

        migrate.downgrade(db_url, "-1")
        assert _current_revision(db_url) == "0026"
        assert "turbine" not in checks()["ck_series_groups_kind"]
        assert all(word in checks()["ck_series_groups_kind"] for word in ("metering", "irradiance"))
        assert not any(word in checks()["ck_series_group_members_role"] for word in ROLES_0027)
        assert all(word in checks()["ck_series_group_members_role"] for word in (*ROLES_0025, *ROLES_0026))
        with engine.connect() as conn:
            kept = conn.execute(
                text("SELECT role FROM series_group_members ORDER BY group_id, position")
            ).scalars()
            assert kept.all() == ["member", "member", "interval", "register", "ghi", "dhi"]
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(group, {"id": turbine, "name": "WT 1", "kind": "turbine", **tenant})
        migrate.upgrade(db_url, "head", timescale="auto")
        migrate.check(db_url)
        with engine.begin() as conn:
            add(conn, turbine, "WT 1", "turbine", ("power",))
            # Without the other two groups the downgrades of 0026 and 0025 meet the turbine group next.
            conn.execute(
                text("DELETE FROM series_groups WHERE id IN (:meter, :site)"), {"meter": meter, "site": site}
            )
        # A target that leaves the tables in place is refused, absolute or relative, wherever
        # it ends between 0026 and 0003.
        # The first target is tried from head and leaves the schema at 0027, where the
        # relative ones start; `steps` counts from 0027 down to 0002.
        steps = 27 - 2
        for target in ("0026", "-1", "0010", f"head-{steps - 1 + above}", f"-{steps - 1}"):
            with pytest.raises(RuntimeError, match=r"1 turbine group\(s\) and 1 member\(s\)"):
                migrate.downgrade(db_url, target)
            assert _current_revision(db_url) == "0027"
        # The tables go with 0003: the turbine group stops no downgrade past it, in 0027, 0026
        # or 0025, also when the target is relative.
        migrate.downgrade(db_url, f"-{steps}")
        assert _current_revision(db_url) == "0002"
        assert "series_groups" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0019_installs_procrastinate_3_12_and_downgrades(db_url, fresh_schema):
    """0019 adds lock modes, the new defer functions and the lock index; its downgrade leaves
    the 3.11 schema, in which a job is deferred, fetched and retried as before."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    functions = text("SELECT proname FROM pg_proc WHERE proname LIKE 'procrastinate\\_defer%' ORDER BY 1")
    source = text("SELECT prosrc FROM pg_proc WHERE proname = :name")
    index = text(
        "SELECT indisvalid FROM pg_index JOIN pg_class ON pg_class.oid = indexrelid "
        "WHERE relname = 'procrastinate_jobs_todo_doing_lock_idx_v1'"
    )
    fetch = text("SELECT id, status FROM procrastinate_fetch_job_v2(ARRAY['q0019']::varchar[], NULL)")
    try:
        with engine.begin() as conn:
            columns = {c["name"] for c in inspect(conn).get_columns("procrastinate_jobs")}
            assert "lock_mode" in columns
            assert conn.execute(index).scalar_one() is True
            # The functions 3.11 calls are still there: its worker may run during the upgrade.
            assert conn.execute(functions).scalars().all() == [
                "procrastinate_defer_jobs_v1",
                "procrastinate_defer_jobs_v2",
                "procrastinate_defer_periodic_job_v2",
                "procrastinate_defer_periodic_job_v3",
            ]
            # A running job whose retry meets a queued job with the same queueing lock is
            # closed as failed; a failed one in that position still raises and stays as it is.
            job = text(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, queueing_lock, status) "
                "VALUES ('q0019', 't', 'Q', CAST(:status AS procrastinate_job_status)) RETURNING id"
            )
            retry_job = text("SELECT procrastinate_retry_job_v2(:id, now(), NULL, NULL, NULL)")
            state = text("SELECT status, attempts FROM procrastinate_jobs WHERE id = :id")
            running = conn.execute(job, {"status": "doing"}).scalar_one()
            failed = conn.execute(job, {"status": "failed"}).scalar_one()
            conn.execute(job, {"status": "todo"})
            conn.execute(retry_job, {"id": running})
            assert conn.execute(state, {"id": running}).one() == ("failed", 1)
            with pytest.raises(IntegrityError, match="procrastinate_jobs_queueing_lock_idx"):
                with conn.begin_nested():
                    conn.execute(retry_job, {"id": failed})
            assert conn.execute(state, {"id": failed}).one() == ("failed", 0)
            conn.execute(text("DELETE FROM procrastinate_jobs"))
            # A 'mutex' job scheduled for later does not hold its lock; an 'ordered' one does.
            defer = text(
                "SELECT unnest(procrastinate_defer_jobs_v2(ARRAY[ROW('q0019', 't', 0, 'L', NULL, "
                "'{}'::jsonb, CAST(:at AS timestamptz), CAST(:mode AS procrastinate_lock_mode))]"
                "::procrastinate_job_to_defer_v2[]))"
            )
            conn.execute(defer, {"at": "2999-01-01", "mode": "mutex"})
            due = conn.execute(defer, {"at": None, "mode": "mutex"}).scalar_one()
            assert conn.execute(fetch).one() == (due, "doing")
            conn.execute(text("DELETE FROM procrastinate_jobs"))
            conn.execute(defer, {"at": "2999-01-01", "mode": "ordered"})
            conn.execute(defer, {"at": None, "mode": "ordered"})
            assert conn.execute(fetch).one() == (None, None)
            conn.execute(text("DELETE FROM procrastinate_jobs"))
        migrate.downgrade(db_url, "0018")
        assert _current_revision(db_url) == "0018"
        with engine.begin() as conn:
            columns = {c["name"] for c in inspect(conn).get_columns("procrastinate_jobs")}
            assert "lock_mode" not in columns
            assert conn.execute(index).first() is None
            assert conn.execute(functions).scalars().all() == [
                "procrastinate_defer_jobs_v1",
                "procrastinate_defer_periodic_job_v2",
            ]
            types = text("SELECT count(*) FROM pg_type WHERE typname LIKE 'procrastinate\\_%lock\\_mode'")
            assert conn.execute(types).scalar_one() == 0
            retry = conn.execute(source, {"name": "procrastinate_retry_job_v2"}).scalar_one()
            assert "unique_violation" not in retry
            fetch_job = conn.execute(source, {"name": "procrastinate_fetch_job_v2"}).scalar_one()
            assert "jobs.lock IS NULL" in fetch_job and "lock_mode" not in fetch_job
            # 3.11's calls work: a periodic defer, the fetch and a retry.
            job = conn.execute(
                text(
                    "SELECT procrastinate_defer_periodic_job_v2("
                    "'q0019', 'L', NULL, 't', 0, 'p', 1, '{}'::jsonb)"
                )
            ).scalar_one()
            assert conn.execute(fetch).one() == (job, "doing")
            conn.execute(text("SELECT procrastinate_retry_job_v2(:id, now(), NULL, NULL, NULL)"), {"id": job})
            status = text("SELECT status, attempts FROM procrastinate_jobs WHERE id = :id")
            assert conn.execute(status, {"id": job}).one() == ("todo", 1)
            conn.execute(text("DELETE FROM procrastinate_periodic_defers"))
            conn.execute(text("DELETE FROM procrastinate_jobs"))
        migrate.upgrade(db_url, "head", timescale="auto")
        with engine.connect() as conn:
            assert conn.execute(index).scalar_one() is True
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0019_can_be_run_again_after_an_interrupted_index_build(db_url, fresh_schema):
    """0019 builds its index outside a transaction, first. An interrupted upgrade leaves the
    database at 0018 with that index, invalid or complete; running it again finishes."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    name = "procrastinate_jobs_todo_doing_lock_idx_v1"
    state = text(
        "SELECT indisvalid, indexdef FROM pg_index JOIN pg_class ON pg_class.oid = indexrelid "
        "JOIN pg_indexes ON indexname = relname WHERE relname = :name"
    )
    try:
        for left_valid in (False, True):
            migrate.downgrade(db_url, "0018")
            with engine.begin() as conn:
                assert conn.execute(state, {"name": name}).first() is None
                if left_valid:
                    conn.execute(
                        text(
                            f"CREATE INDEX {name} ON procrastinate_jobs (lock) WHERE status = ANY "
                            "(ARRAY['todo'::procrastinate_job_status, 'doing'::procrastinate_job_status])"
                        )
                    )
                else:
                    conn.execute(text(f"CREATE INDEX {name} ON procrastinate_jobs (id)"))
                    conn.execute(
                        text(
                            "UPDATE pg_index SET indisvalid = false "
                            "WHERE indexrelid = CAST(:name AS regclass)"
                        ),
                        {"name": name},
                    )
            migrate.upgrade(db_url, "0019", timescale="auto")
            assert _current_revision(db_url) == "0019"
            with engine.connect() as conn:
                valid, definition = conn.execute(state, {"name": name}).one()
                assert valid is True
                assert "(lock) WHERE" in definition
    finally:
        engine.dispose()
        fresh_schema("auto")


# What Procrastinate 3.12's own schema no longer has and ours keeps until its two "post"
# migrations run (see revision 0019).
KEPT_FOR_3_11_WORKERS = {
    ("function", "procrastinate_defer_jobs_v1"),
    ("function", "procrastinate_defer_periodic_job_v2"),
    ("type", "procrastinate_job_to_defer_v1"),
    ("index", "procrastinate_jobs_id_lock_idx_v1"),
}
PROCRASTINATE_OBJECTS = """
SELECT 'function', proname, pg_get_function_arguments(p.oid) || ' -> '
       || pg_get_function_result(p.oid) || E'\\n' || prosrc
  FROM pg_proc p WHERE pronamespace = current_schema()::regnamespace AND proname LIKE 'procrastinate\\_%'
UNION ALL
SELECT 'column', table_name || '.' || column_name,
       udt_name || ' ' || is_nullable || ' ' || coalesce(column_default, '')
  FROM information_schema.columns
 WHERE table_schema = current_schema() AND table_name LIKE 'procrastinate\\_%'
UNION ALL
SELECT 'index', indexname, replace(indexdef, ' ON ' || schemaname || '.', ' ON ')
  FROM pg_indexes WHERE schemaname = current_schema() AND tablename LIKE 'procrastinate\\_%'
UNION ALL
SELECT 'type', typname, coalesce(
           (SELECT string_agg(enumlabel, ',' ORDER BY enumsortorder) FROM pg_enum WHERE enumtypid = t.oid),
           (SELECT string_agg(attname || ' ' || format_type(atttypid, atttypmod), ',' ORDER BY attnum)
              FROM pg_attribute WHERE attrelid = t.typrelid AND attnum > 0 AND NOT attisdropped))
  FROM pg_type t LEFT JOIN pg_class c ON c.oid = t.typrelid
 WHERE typnamespace = current_schema()::regnamespace AND typname LIKE 'procrastinate\\_%'
   AND (typtype = 'e' OR (typtype = 'c' AND c.relkind = 'c'))
UNION ALL
SELECT 'trigger', tgname, replace(pg_get_triggerdef(g.oid), ' ON ' || current_schema() || '.', ' ON ')
  FROM pg_trigger g JOIN pg_class c ON c.oid = g.tgrelid
 WHERE c.relnamespace = current_schema()::regnamespace AND NOT tgisinternal
   AND c.relname LIKE 'procrastinate\\_%'
UNION ALL
SELECT 'constraint', conname, pg_get_constraintdef(o.oid)
  FROM pg_constraint o JOIN pg_class c ON c.oid = o.conrelid
 WHERE c.relnamespace = current_schema()::regnamespace AND c.relname LIKE 'procrastinate\\_%'
"""


def test_the_migrated_queue_schema_is_procrastinates_own_plus_what_3_11_needs(db_url, fresh_schema):
    """Snapshot plus migrations give the schema the installed Procrastinate would create
    itself: every function, column, index, type, trigger and constraint is the same, and ours
    only has more, the objects the 3.12 "post" migrations will drop."""
    from importlib import resources

    fresh_schema("auto")
    own_schema = resources.files("procrastinate.sql").joinpath("schema.sql").read_text()
    engine = create_engine(db_url)

    def objects(conn, schema: str) -> dict[tuple[str, str], str]:
        conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        rows = conn.execute(text(PROCRASTINATE_OBJECTS)).all()
        assert len({(kind, name) for kind, name, _ in rows}) == len(rows)
        return {(kind, name): definition for kind, name, definition in rows}

    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS procrastinate_reference CASCADE"))
            conn.execute(text("CREATE SCHEMA procrastinate_reference"))
            conn.execute(text("SET LOCAL search_path TO procrastinate_reference"))
            with conn.connection.dbapi_connection.cursor() as cursor:
                cursor.execute(own_schema)
            theirs = objects(conn, "procrastinate_reference")
            ours = objects(conn, "public")
            conn.execute(text("DROP SCHEMA procrastinate_reference CASCADE"))
        assert len(theirs) > 50
        assert set(ours) - set(theirs) == KEPT_FOR_3_11_WORKERS
        assert set(theirs) - set(ours) == set()
        assert {key: ours[key] for key in theirs} == theirs
    finally:
        engine.dispose()


def test_0028_adds_reports_and_downgrades(db_url, fresh_schema):
    """0028 brings `reports` and `report_issues`, each with row-level security and the tenant
    policy, their checks and indexes, and the claim function, which only the app role may
    call and which claims a due report across orgs; its downgrade removes all of them, and a
    second upgrade brings them back."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tables = {"reports", "report_issues"}
    policies = text(
        "SELECT tablename FROM pg_policies WHERE policyname = 'tenant' "
        "AND tablename IN ('reports', 'report_issues') AND qual = with_check"
    )
    secured = text(
        "SELECT relname FROM pg_class WHERE relrowsecurity AND relname IN ('reports', 'report_issues')"
    )
    function = text("SELECT prosecdef, proconfig FROM pg_proc WHERE proname = 'tabayyun_claim_due_reports'")
    signature = "tabayyun_claim_due_reports(timestamptz)"
    may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")
    report = uuid.uuid4()
    insert = text(
        "INSERT INTO reports (org_id, workspace_id, id, name, days, schedule, enabled, next_run_at) "
        "VALUES (:o, :w, :id, :name, :days, :schedule, :enabled, :due)"
    )
    row = {
        "o": DEFAULT_ORG_ID,
        "w": DEFAULT_WORKSPACE_ID,
        "id": report,
        "name": "Weekly",
        "days": 7,
        "schedule": "0 6 * * 1",
        "enabled": True,
        "due": datetime(2026, 12, 14, 6, tzinfo=UTC),
    }

    def present() -> set[str]:
        return set(inspect(engine).get_table_names()) & tables

    def refused(**changed) -> None:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert, row | {"id": uuid.uuid4()} | changed)

    try:
        with engine.connect() as conn:
            assert set(conn.execute(policies).scalars()) == tables
            assert set(conn.execute(secured).scalars()) == tables
            assert conn.execute(function).one() == (True, ["search_path=public, pg_temp"])
            assert conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar() is True
            assert conn.execute(may_call, {"role": "public", "f": signature}).scalar() is False
        indexes = {i["name"] for i in inspect(engine).get_indexes("reports")}
        assert {"uq_reports_workspace_id_lower_name", "ix_reports_next_run_at"} <= indexes
        issue_indexes = {i["name"] for i in inspect(engine).get_indexes("report_issues")}
        assert "ix_report_issues_report_id_created_at" in issue_indexes
        with engine.begin() as conn:
            conn.execute(insert, row)
        # The table's own limits: the window, the name (also in another case), its length.
        refused(name="Other", days=8)
        refused(name="WEEKLY")
        refused(name="x" * 121)
        refused(name="")
        issue = (
            "INSERT INTO report_issues (org_id, workspace_id, id, report_id, trigger, window_start, "
            "window_end, content, mail_status) VALUES (:o, :w, gen_random_uuid(), :r, :trigger, "
            ":start, :end, '{}', 'none')"
        )
        week = {"start": date(2026, 12, 7), "end": date(2026, 12, 13)}
        for constraint, odd in (
            ("ck_report_issues_trigger", {"trigger": "cron", **week}),
            ("ck_report_issues_window", {"trigger": "schedule", "start": week["end"], "end": week["start"]}),
        ):
            with pytest.raises(IntegrityError, match=constraint), engine.begin() as conn:
                conn.execute(
                    text(issue), {"o": DEFAULT_ORG_ID, "w": DEFAULT_WORKSPACE_ID, "r": report, **odd}
                )
        claim = text("SELECT report_id, org_id, workspace_id FROM tabayyun_claim_due_reports(:now)")
        with engine.begin() as conn:
            early = datetime(2026, 12, 14, 5, 59, tzinfo=UTC)
            assert conn.execute(claim, {"now": early}).all() == []
            due = datetime(2026, 12, 14, 6, tzinfo=UTC)
            assert conn.execute(claim, {"now": due}).all() == [(report, DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID)]
            # The claim is a lease of ten minutes: a second one in the same minute finds nothing.
            assert conn.execute(claim, {"now": due}).all() == []
            leased = conn.execute(text("SELECT next_run_at FROM reports WHERE id = :i"), {"i": report})
            assert leased.scalar_one() == due + timedelta(minutes=10)
        migrate.downgrade(db_url, "0027")
        assert _current_revision(db_url) == "0027" and present() == set()
        with engine.connect() as conn:
            assert conn.execute(function).first() is None
        migrate.upgrade(db_url, "head", timescale="auto")
        assert present() == tables
        with engine.connect() as conn:
            assert set(conn.execute(policies).scalars()) == tables
            assert conn.execute(function).one()[0] is True
            assert conn.execute(text("SELECT count(*) FROM reports")).scalar() == 0
    finally:
        engine.dispose()


def test_0029_lets_a_share_name_a_report_and_downgrades_without_them(db_url, fresh_schema):
    """0029 lets `shares` hold a share of the type `report` that names its report, and makes
    `tabayyun_expire_shares` end one whose report is gone. Its downgrade deletes the report
    shares, live and ended, keeps every other share, and puts the two CHECKs and the function
    back as 0024 made them; a second upgrade brings 0029 back."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    signature = "tabayyun_expire_shares(timestamptz)"
    function = text(
        "SELECT prosecdef, proconfig, prosrc FROM pg_proc WHERE proname = 'tabayyun_expire_shares'"
    )
    may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")
    check_of = text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :name")
    report, gone, series = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    insert = text(
        "INSERT INTO shares (id, org_id, workspace_id, resource_type, resource_id, subject_type, "
        "subject_id, expires_at, token_hash, ended_at, ended_reason) VALUES (:id, :org, :ws, "
        ":resource_type, :resource_id, :subject_type, :subject_id, :expires_at, :token_hash, :ended_at, "
        ":ended_reason)"
    )
    later = datetime(2030, 1, 1, tzinfo=UTC)

    def share(resource_type: str, resource_id: uuid.UUID | None, n: int, **changed) -> dict:
        return {
            "id": uuid.uuid4(),
            "org": DEFAULT_ORG_ID,
            "ws": DEFAULT_WORKSPACE_ID,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "subject_type": "link",
            "subject_id": None,
            "expires_at": later,
            "token_hash": bytes([n]) * 32,
            "ended_at": None,
            "ended_reason": None,
        } | changed

    def state(conn) -> dict[uuid.UUID, tuple]:
        rows = conn.execute(text("SELECT id, resource_type, ended_reason, token_hash IS NULL FROM shares"))
        return {row[0]: tuple(row[1:]) for row in rows}

    def function_state(conn) -> tuple[bool, list[str], bool, bool, bool]:
        secdef, config, source = conn.execute(function).one()
        app = conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar_one()
        public = conn.execute(may_call, {"role": "public", "f": signature}).scalar_one()
        return secdef, config, "FROM reports" in source, app, public

    def checks(conn) -> tuple[str, str]:
        """The two CHECKs' definitions. Both are validated: added NOT VALID so that the scan
        does not lock the table, they must not be left that way."""
        types = conn.execute(check_of, {"name": "ck_shares_resource_type"}).scalar_one()
        resource = conn.execute(check_of, {"name": "ck_shares_resource"}).scalar_one()
        valid = text(
            "SELECT conname FROM pg_constraint WHERE conname LIKE 'ck_shares_%' AND NOT convalidated"
        )
        assert conn.execute(valid).scalars().all() == []
        return types, resource

    live = share("report", report, 1)
    orphan = share("report", gone, 2)
    ended = share("report", report, 3, token_hash=None, ended_at=later, ended_reason="revoked")
    of_series = share("series", series, 4)
    of_overview = share("overview", None, 5)
    kept = {
        of_series["id"]: ("series", "resource_deleted", True),
        of_overview["id"]: ("overview", None, False),
    }
    try:
        with engine.begin() as conn:
            types, resource = checks(conn)
            assert "'report'" in types and "'series'" in types and "'overview'" in types
            assert "'report'" in resource and "'series'" in resource and "resource_id IS NOT NULL" in resource
            assert function_state(conn) == (True, ["search_path=public, pg_temp"], True, True, False)
            conn.execute(
                text(
                    "INSERT INTO reports (org_id, workspace_id, id, name, days) VALUES (:o, :w, :i, 'W', 7)"
                ),
                {"o": DEFAULT_ORG_ID, "w": DEFAULT_WORKSPACE_ID, "i": report},
            )
            for row in (live, orphan, ended, of_series, of_overview):
                conn.execute(insert, row)
        # A report share names its report; the other types' rules are as they were.
        refused = {
            "ck_shares_resource": [share("report", None, 6), share("findings", report, 6)],
            "ck_shares_resource_type": [share("dataset", None, 6), share("reports", None, 6)],
        }
        for constraint, rows in refused.items():
            for row in rows:
                with pytest.raises(IntegrityError, match=f'"{constraint}"'), engine.begin() as conn:
                    conn.execute(insert, row)
        with engine.begin() as conn:
            # The report that is gone and the series that never was: both shares end as
            # `resource_deleted`; the live share of the report that exists stays.
            assert conn.execute(text("SELECT tabayyun_expire_shares(now())")).scalar_one() == 2
            assert state(conn) == kept | {
                live["id"]: ("report", None, False),
                orphan["id"]: ("report", "resource_deleted", True),
                ended["id"]: ("report", "revoked", True),
            }
            assert conn.execute(text("SELECT tabayyun_expire_shares(now())")).scalar_one() == 0

        migrate.downgrade(db_url, "0028")
        assert _current_revision(db_url) == "0028"
        with engine.begin() as conn:
            # Report shares are gone, whatever their state; the others are untouched.
            assert state(conn) == kept
            assert conn.execute(text("SELECT count(*) FROM reports")).scalar_one() == 1
            types, resource = checks(conn)
            assert "'report'" not in types and "'report'" not in resource
            assert function_state(conn) == (True, ["search_path=public, pg_temp"], False, True, False)
            assert conn.execute(text("SELECT tabayyun_expire_shares(now())")).scalar_one() == 0
        with pytest.raises(IntegrityError, match='"ck_shares_resource_type"'), engine.begin() as conn:
            conn.execute(insert, share("report", None, 7))
        with pytest.raises(IntegrityError, match='"ck_shares_resource"'), engine.begin() as conn:
            conn.execute(insert, share("overview", report, 7))

        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        with engine.begin() as conn:
            assert state(conn) == kept
            assert function_state(conn) == (True, ["search_path=public, pg_temp"], True, True, False)
            again = share("report", report, 8)
            conn.execute(insert, again)
            conn.execute(text("DELETE FROM reports WHERE id = :i"), {"i": report})
            assert conn.execute(text("SELECT tabayyun_expire_shares(now())")).scalar_one() == 1
            assert state(conn)[again["id"]] == ("report", "resource_deleted", True)
    finally:
        engine.dispose()


ROLES_0034 = ("air_pressure", "wind_direction", "status")


def test_0034_takes_the_turbine_iec_filter_roles(db_url, fresh_schema):
    """Spec 069: 0034 lets a member's role be `air_pressure`, `wind_direction` or `status`,
    the optional members of the IEC 61400-12-1 filter. Its downgrade refuses, naming what is
    in the way, while such a member exists, and restores the role check of 0033 without them
    (the roles `plant` and `reference` stay); a downgrade that ends below 0003 drops the
    tables anyway and is not refused."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, group_id = "00000000-0000-0000-0000-0000000033f1", "00000000-0000-0000-0000-0000000033f2"
    series = [f"00000000-0000-0000-0000-00000033a{i:03d}" for i in range(5)]
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def roles() -> str:
        found = {
            c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("series_group_members")
        }
        return found["ck_series_group_members_role"]

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        assert all(
            word in roles() for word in (*ROLES_0027, "temperature", "plant", "reference", *ROLES_0034)
        )
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'turbines')"
                ),
                {"id": source, **tenant},
            )
            for i, sid in enumerate(series):
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": f"wt1-{i}", **tenant},
                )
            conn.execute(group, {"id": group_id, "name": "WT 1", "kind": "turbine", **tenant})
            for position, role in enumerate(("power", "wind_speed", *ROLES_0034)):
                conn.execute(
                    member,
                    {
                        "group": group_id,
                        "series": series[position],
                        "role": role,
                        "position": position,
                        **tenant,
                    },
                )
        # An unknown role is still refused.
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member,
                {"group": group_id, "series": series[0], "role": "rotor", "position": 5, **tenant},
            )
        in_the_way = r"3 member\(s\) with role `air_pressure`, `wind_direction` or `status`"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0033")
        assert _current_revision(db_url) == "0034"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE series_group_members SET role = 'wind_speed' "
                    "WHERE group_id = :g AND position >= 2"
                ),
                {"g": group_id},
            )
        migrate.downgrade(db_url, "0033")
        assert _current_revision(db_url) == "0033"
        assert all(word not in roles() for word in ROLES_0034)
        assert all(word in roles() for word in (*ROLES_0027, "temperature", "plant", "reference"))
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        assert all(word in roles() for word in (*ROLES_0034, "plant", "reference"))
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0032_takes_the_turbine_temperature_role(db_url, fresh_schema):
    """Spec 065: 0032 lets a member's role be `temperature`, the optional ambient temperature
    of a turbine group. Its downgrade refuses, naming what is in the way, while such a member
    exists, and restores the role check of 0027 without it; a downgrade that ends below 0003
    drops the tables anyway and is not refused."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, group_id = "00000000-0000-0000-0000-0000000032f1", "00000000-0000-0000-0000-0000000032f2"
    series = [f"00000000-0000-0000-0000-00000032a{i:03d}" for i in range(3)]
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def roles() -> str:
        found = {
            c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("series_group_members")
        }
        return found["ck_series_group_members_role"]

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        assert all(word in roles() for word in (*ROLES_0027, "temperature"))
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'turbines')"
                ),
                {"id": source, **tenant},
            )
            for i, sid in enumerate(series):
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": f"wt1-{i}", **tenant},
                )
            conn.execute(group, {"id": group_id, "name": "WT 1", "kind": "turbine", **tenant})
            for position, role in enumerate(("power", "wind_speed", "temperature")):
                conn.execute(
                    member,
                    {
                        "group": group_id,
                        "series": series[position],
                        "role": role,
                        "position": position,
                        **tenant,
                    },
                )
        # An unknown role is still refused.
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member,
                {"group": group_id, "series": series[0], "role": "rotor", "position": 3, **tenant},
            )
        in_the_way = r"1 member\(s\) with role `temperature`"
        migrate.downgrade(db_url, "0032")
        assert _current_revision(db_url) == "0032"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0031")
        assert _current_revision(db_url) == "0032"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE series_group_members SET role = 'wind_speed' WHERE group_id = :g AND position = 2"
                ),
                {"g": group_id},
            )
        migrate.downgrade(db_url, "0031")
        assert _current_revision(db_url) == "0031"
        assert "temperature" not in roles()
        assert all(word in roles() for word in ROLES_0027)
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        assert "temperature" in roles()
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0033_takes_reference_groups(db_url, fresh_schema):
    """Spec 067: 0033 lets `series_groups.kind` be `reference` and a member's role `plant` or
    `reference`. Its downgrade refuses, naming what is in the way, while a reference group or
    such a member exists, and restores the checks of 0032 without them; a downgrade that ends
    below 0003 drops the tables anyway and is not refused."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, group_id = "00000000-0000-0000-0000-0000000033f1", "00000000-0000-0000-0000-0000000033f2"
    series = [f"00000000-0000-0000-0000-00000033a{i:03d}" for i in range(2)]
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def checks() -> dict[str, str]:
        kinds = {c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("series_groups")}
        roles = {
            c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("series_group_members")
        }
        return {**kinds, **roles}

    try:
        old_kinds = ("related", "redundant", "balance", "metering", "irradiance", "turbine")
        old_roles = (*ROLES_0025, *ROLES_0026, *ROLES_0027, "temperature")
        assert _current_revision(db_url) == migrate.head_revision()
        checks_now = checks()
        assert all(word in checks_now["ck_series_groups_kind"] for word in (*old_kinds, "reference"))
        assert all(word in checks_now["ck_series_group_members_role"] for word in (*old_roles, "plant"))
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'references')"
                ),
                {"id": source, **tenant},
            )
            for i, sid in enumerate(series):
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": f"pv-ghi-{i}", **tenant},
                )
            conn.execute(group, {"id": group_id, "name": "Plant vs reference", "kind": "reference", **tenant})
            for position, role in enumerate(("plant", "reference")):
                conn.execute(
                    member,
                    {
                        "group": group_id,
                        "series": series[position],
                        "role": role,
                        "position": position,
                        **tenant,
                    },
                )
        # An unknown kind and an unknown role are still refused.
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(
                group,
                {"id": "00000000-0000-0000-0000-0000000033f9", "name": "X", "kind": "mirror", **tenant},
            )
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member,
                {"group": group_id, "series": series[0], "role": "mirror", "position": 2, **tenant},
            )
        in_the_way = r"1 reference group\(s\) and 2 member\(s\) with a reference role"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0032")
        assert _current_revision(db_url) == "0033"
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM series_group_members WHERE group_id = :g"), {"g": group_id})
            conn.execute(text("DELETE FROM series_groups WHERE id = :g"), {"g": group_id})
        migrate.downgrade(db_url, "0032")
        assert _current_revision(db_url) == "0032"
        assert "reference" not in checks()["ck_series_groups_kind"]
        assert "plant" not in checks()["ck_series_group_members_role"]
        assert all(word in checks()["ck_series_groups_kind"] for word in old_kinds)
        assert all(word in checks()["ck_series_group_members_role"] for word in old_roles)
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        assert "reference" in checks()["ck_series_groups_kind"]
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0035_takes_statistics_groups(db_url, fresh_schema):
    """Spec 071: 0035 lets `series_groups.kind` be `statistics` and a member's role `mean`,
    `min`, `max` or `std`. Its downgrade refuses, naming what is in the way, while a statistics
    group or such a member exists, and restores the checks of 0034 (the IEC filter roles
    staying in the role check) without them; a downgrade that ends below 0003 drops the tables
    anyway and is not refused."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, group_id = "00000000-0000-0000-0000-0000000035f1", "00000000-0000-0000-0000-0000000035f2"
    series = [f"00000000-0000-0000-0000-00000035a{i:03d}" for i in range(3)]
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def checks() -> dict[str, str]:
        kinds = {c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("series_groups")}
        roles = {
            c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("series_group_members")
        }
        return {**kinds, **roles}

    try:
        old_kinds = ("related", "redundant", "balance", "metering", "irradiance", "turbine", "reference")
        old_roles = (
            *ROLES_0025,
            *ROLES_0026,
            *ROLES_0027,
            "temperature",
            "plant",
            "reference",
            "air_pressure",
            "wind_direction",
            "status",
        )
        assert _current_revision(db_url) == migrate.head_revision()
        checks_now = checks()
        assert all(word in checks_now["ck_series_groups_kind"] for word in (*old_kinds, "statistics"))
        assert all(word in checks_now["ck_series_group_members_role"] for word in (*old_roles, "mean", "std"))
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'statistics')"
                ),
                {"id": source, **tenant},
            )
            for i, sid in enumerate(series):
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": f"ws-{i}", **tenant},
                )
            conn.execute(group, {"id": group_id, "name": "Wind statistics", "kind": "statistics", **tenant})
            for position, role in enumerate(("mean", "min", "max")):
                conn.execute(
                    member,
                    {
                        "group": group_id,
                        "series": series[position],
                        "role": role,
                        "position": position,
                        **tenant,
                    },
                )
        # An unknown kind and an unknown role are still refused.
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(
                group,
                {"id": "00000000-0000-0000-0000-0000000035f9", "name": "X", "kind": "mirror", **tenant},
            )
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member,
                {"group": group_id, "series": series[0], "role": "mirror", "position": 3, **tenant},
            )
        in_the_way = r"1 statistics group\(s\) and 3 member\(s\) with a statistics role"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0034")
        assert _current_revision(db_url) == "0035"
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM series_group_members WHERE group_id = :g"), {"g": group_id})
            conn.execute(text("DELETE FROM series_groups WHERE id = :g"), {"g": group_id})
        migrate.downgrade(db_url, "0034")
        assert _current_revision(db_url) == "0034"
        assert "statistics" not in checks()["ck_series_groups_kind"]
        assert "mean" not in checks()["ck_series_group_members_role"]
        assert all(word in checks()["ck_series_groups_kind"] for word in old_kinds)
        assert all(word in checks()["ck_series_group_members_role"] for word in old_roles)
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        assert "statistics" in checks()["ck_series_groups_kind"]
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


ROLES_0035 = ("mean", "min", "max", "std")


def test_0036_takes_the_turbine_event_log_role(db_url, fresh_schema):
    """Spec 072: 0036 lets a member's role be `event_log`, the optional event log of a
    turbine group. Its downgrade refuses, naming what is in the way, while such a member
    exists, and restores the role check of 0035 without it (the statistics roles stay); a
    downgrade that ends below 0003 drops the tables anyway and is not refused."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, group_id = "00000000-0000-0000-0000-0000000036f1", "00000000-0000-0000-0000-0000000036f2"
    series = [f"00000000-0000-0000-0000-00000036a{i:03d}" for i in range(3)]
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def roles() -> str:
        found = {
            c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("series_group_members")
        }
        return found["ck_series_group_members_role"]

    try:
        old_roles = (
            *ROLES_0025,
            *ROLES_0026,
            *ROLES_0027,
            "temperature",
            "plant",
            "reference",
            *ROLES_0034,
            *ROLES_0035,
        )
        assert _current_revision(db_url) == migrate.head_revision()
        assert all(word in roles() for word in (*old_roles, "event_log"))
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'turbines')"
                ),
                {"id": source, **tenant},
            )
            for i, sid in enumerate(series):
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": f"wt1-{i}", **tenant},
                )
            conn.execute(group, {"id": group_id, "name": "WT 1", "kind": "turbine", **tenant})
            for position, role in enumerate(("power", "wind_speed", "event_log")):
                conn.execute(
                    member,
                    {
                        "group": group_id,
                        "series": series[position],
                        "role": role,
                        "position": position,
                        **tenant,
                    },
                )
        # An unknown role is still refused.
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member,
                {"group": group_id, "series": series[0], "role": "alarm", "position": 3, **tenant},
            )
        in_the_way = r"1 member\(s\) with role `event_log`"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0035")
        assert _current_revision(db_url) == "0036"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE series_group_members SET role = 'wind_speed' "
                    "WHERE group_id = :g AND position >= 2"
                ),
                {"g": group_id},
            )
        migrate.downgrade(db_url, "0035")
        assert _current_revision(db_url) == "0035"
        assert "event_log" not in roles()
        assert all(word in roles() for word in old_roles)
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        assert "event_log" in roles()
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


ROLES_0036 = ("event_log",)


def test_0037_takes_the_well_state_group_kind_and_roles(db_url, fresh_schema):
    """Spec 073: 0037 lets a group's kind be `well` and a member's role `signal` or `state`.
    Its downgrade refuses, naming what is in the way, while a well group or a member with one
    of the new roles exists, and restores the checks of 0036 without them (the event-log role
    stays); a downgrade that ends below 0003 drops the tables anyway and is not refused."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, group_id = "00000000-0000-0000-0000-0000000037f1", "00000000-0000-0000-0000-0000000037f2"
    series = [f"00000000-0000-0000-0000-00000037a{i:03d}" for i in range(3)]
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def checks(table: str) -> dict[str, str]:
        return {c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints(table)}

    try:
        old_roles = (
            *ROLES_0025,
            *ROLES_0026,
            *ROLES_0027,
            "temperature",
            "plant",
            "reference",
            *ROLES_0034,
            *ROLES_0035,
            *ROLES_0036,
        )
        old_kinds = (
            "related",
            "redundant",
            "balance",
            "metering",
            "irradiance",
            "turbine",
            "reference",
            "statistics",
        )
        assert _current_revision(db_url) == migrate.head_revision()
        kinds = checks("series_groups")["ck_series_groups_kind"]
        roles = checks("series_group_members")["ck_series_group_members_role"]
        assert all(word in kinds for word in (*old_kinds, "well"))
        assert all(word in roles for word in (*old_roles, "signal", "state"))
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'wells')"
                ),
                {"id": source, **tenant},
            )
            for i, sid in enumerate(series):
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": f"3w-1-{i}", **tenant},
                )
            conn.execute(group, {"id": group_id, "name": "Well 3W-1", "kind": "well", **tenant})
            for position, role in enumerate(("signal", "signal", "state")):
                conn.execute(
                    member,
                    {
                        "group": group_id,
                        "series": series[position],
                        "role": role,
                        "position": position,
                        **tenant,
                    },
                )
        # An unknown role and an unknown kind are still refused.
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member,
                {"group": group_id, "series": series[0], "role": "alarm", "position": 3, **tenant},
            )
        with pytest.raises(IntegrityError, match="ck_series_groups_kind"), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
                    "VALUES (:id, :org, :ws, 'Reservoir', 'reservoir')"
                ),
                {"id": "00000000-0000-0000-0000-0000000037f3", **tenant},
            )
        in_the_way = r"1 well group\(s\) and 3 member\(s\) with a well role exist"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0036")
        assert _current_revision(db_url) == "0037"
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE series_group_members SET role = 'member' WHERE group_id = :g"),
                {"g": group_id},
            )
            conn.execute(
                text("UPDATE series_groups SET kind = 'related' WHERE id = :g"),
                {"g": group_id},
            )
        migrate.downgrade(db_url, "0036")
        assert _current_revision(db_url) == "0036"
        roles = checks("series_group_members")["ck_series_group_members_role"]
        kinds = checks("series_groups")["ck_series_groups_kind"]
        assert "well" not in kinds and "signal" not in roles and "state" not in roles
        assert all(word in roles for word in old_roles)
        assert all(word in kinds for word in old_kinds)
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        assert "signal" in checks("series_group_members")["ck_series_group_members_role"]
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


ROLES_0037 = ("signal", "state")


def test_0038_takes_the_choke_and_flow_roles(db_url, fresh_schema):
    """Spec 077: 0038 lets a member's role be `choke` or `flow`, the pair a well group's
    choke-vs-flow check reads. Its downgrade refuses, naming what is in the way, while a
    member with one of the new roles exists, and restores the roles of 0037 without them
    (`signal` and `state` stay); the kind check is not touched."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source, group_id = "00000000-0000-0000-0000-0000000038f1", "00000000-0000-0000-0000-0000000038f2"
    series = [f"00000000-0000-0000-0000-00000038a{i:03d}" for i in range(3)]
    group = text(
        "INSERT INTO series_groups (id, org_id, workspace_id, name, kind) "
        "VALUES (:id, :org, :ws, :name, :kind)"
    )
    member = text(
        "INSERT INTO series_group_members (group_id, org_id, series_id, role, position) "
        "VALUES (:group, :org, :series, :role, :position)"
    )

    def checks(table: str) -> dict[str, str]:
        return {c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints(table)}

    try:
        old_roles = (
            *ROLES_0025,
            *ROLES_0026,
            *ROLES_0027,
            "temperature",
            "plant",
            "reference",
            *ROLES_0034,
            *ROLES_0035,
            *ROLES_0036,
            *ROLES_0037,
        )
        assert _current_revision(db_url) == migrate.head_revision()
        kinds_before = checks("series_groups")["ck_series_groups_kind"]
        roles = checks("series_group_members")["ck_series_group_members_role"]
        assert all(word in roles for word in (*old_roles, "choke", "flow"))
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (id, org_id, workspace_id, type, name) "
                    "VALUES (:id, :org, :ws, 'upload', 'wells')"
                ),
                {"id": source, **tenant},
            )
            for i, sid in enumerate(series):
                conn.execute(
                    text(
                        "INSERT INTO series (id, org_id, workspace_id, source_id, external_id, name) "
                        "VALUES (:id, :org, :ws, :src, :name, :name)"
                    ),
                    {"id": sid, "src": source, "name": f"3w-1-{i}", **tenant},
                )
            conn.execute(group, {"id": group_id, "name": "Well 3W-1", "kind": "well", **tenant})
            for position, role in enumerate(("choke", "flow", "state")):
                conn.execute(
                    member,
                    {
                        "group": group_id,
                        "series": series[position],
                        "role": role,
                        "position": position,
                        **tenant,
                    },
                )
        # An unknown role is still refused.
        with pytest.raises(IntegrityError, match="ck_series_group_members_role"), engine.begin() as conn:
            conn.execute(
                member,
                {"group": group_id, "series": series[0], "role": "alarm", "position": 3, **tenant},
            )
        in_the_way = r"2 member\(s\) with the role `choke` or `flow` exist"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0037")
        assert _current_revision(db_url) == "0038"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE series_group_members SET role = 'signal' "
                    "WHERE group_id = :g AND role IN ('choke', 'flow')"
                ),
                {"g": group_id},
            )
        migrate.downgrade(db_url, "0037")
        assert _current_revision(db_url) == "0037"
        roles = checks("series_group_members")["ck_series_group_members_role"]
        assert "choke" not in roles and "flow" not in roles
        assert all(word in roles for word in old_roles)
        assert checks("series_groups")["ck_series_groups_kind"] == kinds_before
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        roles = checks("series_group_members")["ck_series_group_members_role"]
        assert "choke" in roles and "flow" in roles
        migrate.check(db_url)
        # The tables go with 0003: a choke/flow member stops no downgrade past it.
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE series_group_members SET role = 'choke' WHERE group_id = :g AND role = 'signal'"
                ),
                {"g": group_id},
            )
        migrate.downgrade(db_url, "0002")
        assert _current_revision(db_url) == "0002"
        assert "series_groups" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0039_takes_historian_publish_targets(db_url, fresh_schema):
    """0039 lets `publish_targets.type` be `pi_web_api` or `opc_ua` (spec 085) and still
    refuses other values. Its downgrade refuses, naming what is in the way, while a target of
    one of those types exists, and leaves the schema at 0039; without them it restores the
    check of 0022, which keeps Parquet and table targets. A downgrade that ends below 0022
    drops the table anyway and is not refused."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    source = "00000000-0000-0000-0000-000000004001"
    add = text(
        "INSERT INTO publish_targets (id, org_id, workspace_id, name, type, config) "
        "VALUES (gen_random_uuid(), :org, :ws, :name, :type, CAST(:config AS jsonb))"
    )
    historian = f'{{"source_id": "{source}", "suffix": ".CORR"}}'

    def check() -> str:
        found = {c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("publish_targets")}
        return str(found["ck_publish_targets_type"])

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        assert all(word in check() for word in ("parquet", "sql_table", "pi_web_api", "opc_ua"))
        with engine.begin() as conn:
            conn.execute(add, {"name": "files", "type": "parquet", "config": '{"folder": "a"}', **tenant})
            conn.execute(add, {"name": "table", "type": "sql_table", "config": "{}", **tenant})
            conn.execute(add, {"name": "pi", "type": "pi_web_api", "config": historian, **tenant})
            conn.execute(add, {"name": "ua", "type": "opc_ua", "config": historian, **tenant})
        with pytest.raises(IntegrityError, match="ck_publish_targets_type"), engine.begin() as conn:
            conn.execute(add, {"name": "s3", "type": "s3", "config": "{}", **tenant})
        in_the_way = r"2 publish target\(s\) of the type `pi_web_api` or `opc_ua` exist"
        with pytest.raises(RuntimeError, match=in_the_way):
            migrate.downgrade(db_url, "0038")
        assert _current_revision(db_url) == "0039"
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM publish_targets WHERE type IN ('pi_web_api', 'opc_ua')"))
        migrate.downgrade(db_url, "0038")
        assert _current_revision(db_url) == "0038"
        assert "pi_web_api" not in check() and "opc_ua" not in check()
        assert "parquet" in check() and "sql_table" in check()
        with pytest.raises(IntegrityError, match="ck_publish_targets_type"), engine.begin() as conn:
            conn.execute(add, {"name": "pi", "type": "pi_web_api", "config": historian, **tenant})
        with engine.connect() as conn:
            kept = conn.execute(text("SELECT name FROM publish_targets ORDER BY name")).scalars().all()
        assert kept == ["files", "table"]
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        migrate.check(db_url)
        # The table goes with 0022: a historian target stops no downgrade past it.
        with engine.begin() as conn:
            conn.execute(add, {"name": "pi", "type": "pi_web_api", "config": historian, **tenant})
        migrate.downgrade(db_url, "0021")
        assert _current_revision(db_url) == "0021"
        assert "publish_targets" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0040_gives_threshold_suggestions_a_suite_an_effect_and_accepted(db_url, fresh_schema):
    """0040 adds `suite_id` (a deleted suite leaves the suggestion without one) and `effect`
    to `threshold_suggestions` and lets `status` be `accepted` (spec 086), and still refuses
    other values. Its downgrade turns accepted suggestions into dismissed ones, keeps who
    decided and the values, drops the two columns and restores the check of 0023."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    series, suite = "00000000-0000-0000-0000-000000004101", "00000000-0000-0000-0000-000000004102"
    add = text(
        "INSERT INTO threshold_suggestions (id, org_id, workspace_id, series_id, check_id, status, "
        "param, current_value, suggested_value, decided_at) VALUES (gen_random_uuid(), :org, :ws, "
        ":series, :check, :status, 't', '4.0', '6.3', :decided)"
    )
    with_suite = text(
        "UPDATE threshold_suggestions SET suite_id = :suite, effect = CAST(:effect AS jsonb) "
        "WHERE check_id = :check"
    )
    effect = '{"findings": 4, "silenced": 3, "silenced_confirmed": 0, "capped": false}'
    decided = datetime(2026, 12, 1, tzinfo=UTC)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("threshold_suggestions")}

    def check() -> str:
        found = inspect(engine).get_check_constraints("threshold_suggestions")
        return str({c["name"]: c["sqltext"] for c in found}["ck_threshold_suggestions_status"])

    def rows() -> list[tuple]:
        with engine.connect() as conn:
            listed = conn.execute(
                text(
                    "SELECT check_id, status, suggested_value, decided_at FROM threshold_suggestions "
                    "ORDER BY check_id"
                )
            )
            return [tuple(row) for row in listed]

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        assert {"suite_id", "effect"} <= columns() and "accepted" in check()
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sources (org_id, workspace_id, id, type, name) "
                    "VALUES (:org, :ws, :id, 'upload', 'm')"
                ),
                {"id": series, **tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO series (org_id, workspace_id, id, source_id, external_id, name) "
                    "VALUES (:org, :ws, :id, :id, 'x', 'meter')"
                ),
                {"id": series, **tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO check_suites (org_id, workspace_id, id, name) VALUES (:org, :ws, :id, 's')"
                ),
                {"id": suite, **tenant},
            )
            for check_id, status, at in (
                ("a", "open", None),
                ("b", "accepted", decided),
                ("c", "dismissed", decided),
            ):
                conn.execute(
                    add, {"series": series, "check": check_id, "status": status, "decided": at, **tenant}
                )
            for check_id in ("a", "b"):
                conn.execute(with_suite, {"suite": suite, "effect": effect, "check": check_id})
        with pytest.raises(IntegrityError, match="ck_threshold_suggestions_status"), engine.begin() as conn:
            conn.execute(
                add, {"series": series, "check": "d", "status": "applied", "decided": None, **tenant}
            )
        with pytest.raises(IntegrityError, match="fk_threshold_suggestions_suite_id_check_suites"):
            with engine.begin() as conn:
                conn.execute(with_suite, {"suite": str(uuid.uuid4()), "effect": effect, "check": "c"})
        # A deleted suite leaves its suggestions, without a suite.
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM check_suites WHERE id = :id"), {"id": suite})
            left = conn.execute(
                text("SELECT count(*), count(suite_id), count(effect) FROM threshold_suggestions")
            )
            assert tuple(left.one()) == (3, 0, 2)

        migrate.downgrade(db_url, "0039")
        assert _current_revision(db_url) == "0039"
        assert not {"suite_id", "effect"} & columns()
        assert "accepted" not in check() and "open" in check() and "dismissed" in check()
        assert rows() == [
            ("a", "open", 6.3, None),
            ("b", "dismissed", 6.3, decided),
            ("c", "dismissed", 6.3, decided),
        ]
        with pytest.raises(IntegrityError, match="ck_threshold_suggestions_status"), engine.begin() as conn:
            conn.execute(
                add, {"series": series, "check": "d", "status": "accepted", "decided": None, **tenant}
            )

        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        assert {"suite_id", "effect"} <= columns() and "accepted" in check()
        assert [row[:2] for row in rows()] == [("a", "open"), ("b", "dismissed"), ("c", "dismissed")]
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0041_adds_service_accounts_and_api_tokens_and_downgrades(db_url, fresh_schema):
    """0041 gives `users` a kind (a service user has no email, a person must have one), brings
    `service_accounts` and `api_tokens` with the tenant policy and the app role's DML, the
    trigger that keeps a service account's user row (made, renamed and retired with the
    account), the trigger that keeps a service user out of what is a person's, and the lookup
    function, which runs as its owner with a fixed search path, which only the app role may
    call and which answers a hash with the account's org and workspace and three flags.

    Its downgrade removes all of it: tokens, accounts and the service users themselves, since
    an email is required again. What a service account created stays, without a creator, and
    its audit events stay without an actor; people are untouched."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    account, person = "00000000-0000-0000-0000-000000004111", "00000000-0000-0000-0000-000000004112"
    other_ws, share = "00000000-0000-0000-0000-000000004113", "00000000-0000-0000-0000-000000004114"
    # Not a token: the bytes a hash column holds in this test.
    digest = bytes(range(32))
    tables = ("service_accounts", "api_tokens")
    guarded = ("sessions", "user_identities", "team_members", "org_memberships", "workspace_memberships")
    functions = text(
        "SELECT proname, prosecdef, provolatile, proconfig FROM pg_proc WHERE proname IN "
        "('tabayyun_api_token', 'tabayyun_service_account_user', 'tabayyun_person_only') ORDER BY proname"
    )
    may = text("SELECT has_table_privilege('tabayyun_app', :t, :p)")
    may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")
    triggers = text(
        "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "WHERE NOT t.tgisinternal AND t.tgname IN "
        "('person_only', 'service_account_user')"
    )
    add_account = text(
        "INSERT INTO service_accounts (user_id, org_id, workspace_id, name) VALUES (:id, :org, :ws, :name)"
    )
    add_token = text(
        "INSERT INTO api_tokens (id, org_id, workspace_id, service_account_id, name, role, prefix, "
        "token_hash, expires_at) VALUES (gen_random_uuid(), :org, :ws, :account, 'nightly', :role, "
        "'abcdefgh', :hash, :expires)"
    )
    lookup = text("SELECT * FROM tabayyun_api_token(:hash)")
    user = text("SELECT kind, email, display_name, disabled_at IS NOT NULL FROM users WHERE id = :id")

    def columns(table: str) -> dict[str, bool]:
        return {c["name"]: bool(c["nullable"]) for c in inspect(engine).get_columns(table)}

    def checks(table: str) -> set[str]:
        return {str(c["name"]) for c in inspect(engine).get_check_constraints(table)}

    def refused(match: str, statement: str, **params: object) -> None:
        with pytest.raises(IntegrityError, match=match), engine.begin() as conn:
            conn.execute(text(statement), params)

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        assert set(tables) <= set(inspect(engine).get_table_names())
        assert columns("users")["email"] is True and columns("users")["kind"] is False
        assert {"ck_users_kind", "ck_users_person_email", "ck_users_email_lower"} <= checks("users")
        assert {"ck_api_tokens_role", "ck_api_tokens_name", "ck_api_tokens_revoked"} <= checks("api_tokens")
        assert columns("api_tokens")["expires_at"] is False and columns("api_tokens")["token_hash"] is False
        with engine.connect() as conn:
            for table in tables:
                [(name, command, using, check)] = conn.execute(
                    text("SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = :t"),
                    {"t": table},
                ).all()
                assert (name, command) == ("tenant", "ALL")
                assert "org_id" in using and "app.org_id" in using and using == check
                secured = text("SELECT relrowsecurity FROM pg_class WHERE relname = :t")
                assert conn.execute(secured, {"t": table}).scalar_one() is True
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    assert conn.execute(may, {"t": table, "p": privilege}).scalar_one() is True
            # `users` stays read-only to the app login: the trigger is its only new writer.
            for privilege in ("INSERT", "UPDATE", "DELETE"):
                assert conn.execute(may, {"t": "users", "p": privilege}).scalar_one() is False
            found = {row.proname: row for row in conn.execute(functions)}
            assert set(found) == {
                "tabayyun_api_token",
                "tabayyun_service_account_user",
                "tabayyun_person_only",
            }
            for name in ("tabayyun_api_token", "tabayyun_service_account_user"):
                assert found[name].prosecdef is True
                assert found[name].proconfig == ["search_path=public, pg_temp"]
            assert found["tabayyun_api_token"].provolatile == "s"
            # The guard runs with the rights of whoever writes the row.
            assert found["tabayyun_person_only"].prosecdef is False
            call = {"f": "tabayyun_api_token(bytea)"}
            assert conn.execute(may_call, {"role": "tabayyun_app", **call}).scalar_one() is True
            assert conn.execute(may_call, {"role": "public", **call}).scalar_one() is False
            placed = {tuple(row) for row in conn.execute(triggers)}
            assert placed == {(t, "person_only") for t in guarded} | {
                ("service_accounts", "service_account_user")
            }
            # After the row: row-level security decides before the trigger's owner writes.
            timing = text(
                "SELECT action_timing, event_manipulation FROM information_schema.triggers "
                "WHERE trigger_name = 'service_account_user'"
            )
            assert {tuple(row) for row in conn.execute(timing)} == {
                ("AFTER", "INSERT"),
                ("AFTER", "UPDATE"),
                ("AFTER", "DELETE"),
            }

        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO users (id, email, display_name) VALUES (:id, 'p@example.test', 'P')"),
                {"id": person},
            )
            conn.execute(
                text("INSERT INTO workspaces (id, org_id, name) VALUES (:id, :org, 'other')"),
                {"id": other_ws, **tenant},
            )
            conn.execute(add_account, {"id": account, "name": "nightly export", **tenant})
            # The trigger made the user, of kind `service` without an email, and its org
            # membership as a member.
            assert tuple(conn.execute(user, {"id": account}).one()) == (
                "service",
                None,
                "nightly export",
                False,
            )
            assert conn.execute(
                text("SELECT role FROM org_memberships WHERE user_id = :id"), {"id": account}
            ).scalars().all() == ["member"]
            conn.execute(
                text(
                    "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
                    "VALUES (:org, :ws, :id, 'editor')"
                ),
                {"id": account, **tenant},
            )
            conn.execute(
                add_token,
                {
                    "account": account,
                    "role": "viewer",
                    "hash": digest,
                    "expires": datetime(2999, 1, 1, tzinfo=UTC),
                    **tenant,
                },
            )
            conn.execute(
                text(
                    "INSERT INTO shares (org_id, workspace_id, id, resource_type, subject_type, "
                    "subject_id, created_by) VALUES (:org, :ws, :id, 'overview', 'user', :person, :by)"
                ),
                {"id": share, "by": account, "person": person, **tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO audit_events (id, org_id, actor_user_id, action, target_type, target_id) "
                    "VALUES (gen_random_uuid(), :org, :by, 'share.created', 'share', :id)"
                ),
                {"id": share, "by": account, **tenant},
            )
            found = conn.execute(lookup, {"hash": digest}).one()
            assert (str(found.org_id), str(found.workspace_id), str(found.user_id)) == (
                tenant["org"],
                tenant["ws"],
                account,
            )
            assert (found.role, found.expired, found.revoked, found.disabled) == (
                "viewer",
                False,
                False,
                False,
            )
            assert set(found._fields) == {
                "token_id",
                "org_id",
                "workspace_id",
                "user_id",
                "role",
                "expired",
                "revoked",
                "disabled",
            }
            assert conn.execute(lookup, {"hash": bytes(32)}).first() is None
            # A rename renames the user; expiry, revocation and a disabled account show as flags.
            conn.execute(text("UPDATE service_accounts SET name = 'export', disabled_at = now()"))
            assert conn.execute(user, {"id": account}).one()[2] == "export"
            conn.execute(
                text("UPDATE api_tokens SET expires_at = now() - interval '1 second', revoked_at = now()")
            )
            found = conn.execute(lookup, {"hash": digest}).one()
            assert (found.expired, found.revoked, found.disabled) == (True, True, True)

        # What the checks and the guards refuse.
        refused(
            "ck_users_person_email", "INSERT INTO users (id, display_name) VALUES (gen_random_uuid(), 'x')"
        )
        refused(
            "ck_users_person_email",
            "INSERT INTO users (id, kind, email, display_name) "
            "VALUES (gen_random_uuid(), 'service', 's@example.test', 'x')",
        )
        refused("ck_users_kind", "UPDATE users SET kind = 'robot' WHERE id = :id", id=person)
        refused(
            "ck_api_tokens_role",
            "INSERT INTO api_tokens (id, org_id, workspace_id, service_account_id, name, role, prefix, "
            "token_hash, expires_at) VALUES (gen_random_uuid(), :org, :ws, :a, 'n', 'admin', 'abcdefgh', "
            ":hash, now())",
            a=account,
            hash=bytes(31) + b"\x01",
            **tenant,
        )
        refused(
            "uq_api_tokens_token_hash",
            "INSERT INTO api_tokens (id, org_id, workspace_id, "
            "service_account_id, name, role, prefix, token_hash, expires_at) VALUES (gen_random_uuid(), "
            ":org, :ws, :a, 'n', 'viewer', 'abcdefgh', :hash, now())",
            a=account,
            hash=digest,
            **tenant,
        )
        refused(
            "uq_service_accounts_workspace_id_name",
            "INSERT INTO service_accounts (user_id, org_id, workspace_id, name) "
            "VALUES (gen_random_uuid(), :org, :ws, 'export')",
            **tenant,
        )
        # An account is never made of a person's row, and never moves.
        refused(
            "pk_users",
            "INSERT INTO service_accounts (user_id, org_id, workspace_id, name) VALUES (:id, :org, :ws, 'p')",
            id=person,
            **tenant,
        )
        refused("are fixed", "UPDATE service_accounts SET workspace_id = :other", other=other_ws)
        # A service user stays a member, a viewer or editor of its own workspace, and out of
        # sessions, identities and teams.
        for statement in (
            "UPDATE org_memberships SET role = 'admin' WHERE user_id = :a",
            "UPDATE workspace_memberships SET role = 'admin' WHERE user_id = :a",
            "INSERT INTO workspace_memberships (org_id, workspace_id, user_id, role) "
            "VALUES (:org, :other, :a, 'viewer')",
            "INSERT INTO sessions (id, id_hash, user_id, org_id, sign_in_method, expires_at) "
            "VALUES (gen_random_uuid(), :hash, :a, :org, 'passkey', now() + interval '1 hour')",
            "INSERT INTO user_identities (issuer, subject, user_id, email_at_login) "
            "VALUES ('https://idp.test', 'x', :a, 'x@example.test')",
        ):
            params = {
                k: v
                for k, v in {"a": account, "other": other_ws, "hash": digest, **tenant}.items()
                if f":{k}" in statement
            }
            refused("a service account cannot have this row", statement, **params)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO teams (id, org_id, name) VALUES (:id, :org, 't')"), {"id": share, **tenant}
            )
        refused(
            "a service account cannot have this row",
            "INSERT INTO team_members (org_id, team_id, user_id) VALUES (:org, :t, :a)",
            org=tenant["org"],
            t=share,
            a=account,
        )
        # A person is not held by the guard.
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO org_memberships (org_id, user_id, role) VALUES (:org, :id, 'admin')"),
                {"org": tenant["org"], "id": person},
            )
            conn.execute(
                text("INSERT INTO team_members (org_id, team_id, user_id) VALUES (:org, :t, :id)"),
                {"org": tenant["org"], "t": share, "id": person},
            )

        # Deleting the account takes its tokens and retires its user: no membership, disabled,
        # the row kept, so that the share and the audit event still name it.
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM service_accounts WHERE user_id = :id"), {"id": account})
            assert conn.execute(text("SELECT count(*) FROM api_tokens")).scalar_one() == 0
            assert tuple(conn.execute(user, {"id": account}).one()) == ("service", None, "export", True)
            for table in ("org_memberships", "workspace_memberships"):
                left = text(f"SELECT count(*) FROM {table} WHERE user_id = :id")
                assert conn.execute(left, {"id": account}).scalar_one() == 0
            assert conn.execute(text("SELECT created_by FROM shares")).scalar_one() is not None
            # A second account, live at the downgrade; a deleted workspace takes its accounts.
            conn.execute(add_account, {"id": str(uuid.uuid4()), "name": "second", **tenant})
            conn.execute(
                add_account, {"id": str(uuid.uuid4()), "name": "third", "org": tenant["org"], "ws": other_ws}
            )
            conn.execute(text("DELETE FROM workspaces WHERE id = :id"), {"id": other_ws})
            assert conn.execute(text("SELECT name FROM service_accounts")).scalars().all() == ["second"]
            kinds = text("SELECT count(*) FROM users WHERE kind = 'service'")
            assert conn.execute(kinds).scalar_one() == 3

        migrate.downgrade(db_url, "0040")
        assert _current_revision(db_url) == "0040"
        assert not set(tables) & set(inspect(engine).get_table_names())
        assert columns("users")["email"] is False and "kind" not in columns("users")
        assert not {"ck_users_kind", "ck_users_person_email"} & checks("users")
        with engine.connect() as conn:
            assert conn.execute(functions).all() == [] and conn.execute(triggers).all() == []
            # The service users are gone, the people are not; what the account created stays
            # without a creator, and its audit event without an actor.
            emails = conn.execute(text("SELECT email FROM users ORDER BY email")).scalars().all()
            assert "p@example.test" in emails and None not in emails
            assert (
                conn.execute(text("SELECT count(*) FROM users WHERE id = :id"), {"id": account}).scalar_one()
                == 0
            )
            assert conn.execute(text("SELECT count(*), count(created_by) FROM shares")).one() == (1, 0)
            event = text(
                "SELECT count(*), count(actor_user_id) FROM audit_events WHERE action = 'share.created'"
            )
            assert tuple(conn.execute(event).one()) == (1, 0)
            assert (
                conn.execute(
                    text("SELECT count(*) FROM org_memberships WHERE user_id = :id"), {"id": person}
                ).scalar_one()
                == 1
            )

        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        assert set(tables) <= set(inspect(engine).get_table_names())
        with engine.connect() as conn:
            assert conn.execute(text("SELECT DISTINCT kind FROM users")).scalars().all() == ["person"]
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0042_adds_embed_keys_and_downgrades(db_url, fresh_schema):
    """0042 brings `embed_keys` with the tenant policy and the app role's DML, without any
    column that could hold a secret, with a name that is unique among a workspace's unrevoked
    keys, one to ten origins, and the lookup function: it runs as its owner with a fixed
    search path, only the app role may call it, and it answers a key id with the key's org,
    workspace and origins and whether it is revoked. A key goes with its workspace.

    Its downgrade removes the function and the table; an upgrade brings them back empty."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    key, other_ws = "00000000-0000-0000-0000-000000004201", "00000000-0000-0000-0000-000000004202"
    function = text(
        "SELECT proname, prosecdef, provolatile, proconfig, pg_get_function_result(oid) AS result "
        "FROM pg_proc WHERE proname = 'tabayyun_embed_key'"
    )
    may = text("SELECT has_table_privilege('tabayyun_app', 'embed_keys', :p)")
    may_call = text("SELECT has_function_privilege(:role, 'tabayyun_embed_key(uuid)', 'EXECUTE')")
    add = text(
        "INSERT INTO embed_keys (id, org_id, workspace_id, name, origins) "
        "VALUES (:id, :org, :ws, :name, :origins)"
    )
    lookup = text("SELECT * FROM tabayyun_embed_key(CAST(:id AS uuid))")

    def refused(match: str, statement: str, **params: object) -> None:
        with pytest.raises(IntegrityError, match=match), engine.begin() as conn:
            conn.execute(text(statement), params)

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        columns = {c["name"]: bool(c["nullable"]) for c in inspect(engine).get_columns("embed_keys")}
        assert columns == {
            "id": False,
            "org_id": False,
            "workspace_id": False,
            "name": False,
            "origins": False,
            "created_by": True,
            "created_at": False,
            "last_used_at": True,
            "revoked_at": True,
            "revoked_by": True,
        }
        checks = {str(c["name"]) for c in inspect(engine).get_check_constraints("embed_keys")}
        assert checks == {"ck_embed_keys_name", "ck_embed_keys_origins", "ck_embed_keys_revoked"}
        [index] = [i for i in inspect(engine).get_indexes("embed_keys") if i["unique"]]
        assert (index["name"], index["column_names"]) == (
            "uq_embed_keys_workspace_id_name_live",
            ["workspace_id", "name"],
        )
        assert "revoked_at IS NULL" in index["dialect_options"]["postgresql_where"]
        with engine.connect() as conn:
            [(name, command, using, check)] = conn.execute(
                text(
                    "SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = 'embed_keys'"
                )
            ).all()
            assert (name, command) == ("tenant", "ALL")
            assert "org_id" in using and "app.org_id" in using and using == check
            secured = text("SELECT relrowsecurity FROM pg_class WHERE relname = 'embed_keys'")
            assert conn.execute(secured).scalar_one() is True
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert conn.execute(may, {"p": privilege}).scalar_one() is True
            [found] = conn.execute(function).all()
            assert found.prosecdef is True and found.provolatile == "s"
            assert found.proconfig == ["search_path=public, pg_temp"]
            assert found.result == "TABLE(org_id uuid, workspace_id uuid, origins text[], revoked boolean)"
            assert conn.execute(may_call, {"role": "tabayyun_app"}).scalar_one() is True
            assert conn.execute(may_call, {"role": "public"}).scalar_one() is False

        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO workspaces (id, org_id, name) VALUES (:id, :org, 'other')"),
                {"id": other_ws, **tenant},
            )
            origins = ["https://portal.example.com", "http://localhost:5173"]
            conn.execute(add, {"id": key, "name": "portal", "origins": origins, **tenant})
            row = conn.execute(lookup, {"id": key}).one()
            assert tuple(row) == (DEFAULT_ORG_ID, DEFAULT_WORKSPACE_ID, origins, False)
            assert conn.execute(lookup, {"id": other_ws}).all() == []
            conn.execute(text("UPDATE embed_keys SET revoked_at = now() WHERE id = :id"), {"id": key})
            assert conn.execute(lookup, {"id": key}).one().revoked is True
            # The name of a revoked key is free; the same name in another workspace is too.
            conn.execute(add, {"id": str(uuid.uuid4()), "name": "portal", "origins": origins, **tenant})
            conn.execute(
                add,
                {
                    "id": str(uuid.uuid4()),
                    "name": "portal",
                    "origins": origins,
                    "org": tenant["org"],
                    "ws": other_ws,
                },
            )
        one = {"id": str(uuid.uuid4()), **tenant}
        refused(
            "uq_embed_keys_workspace_id_name_live",
            "INSERT INTO embed_keys (id, org_id, workspace_id, name, origins) "
            "VALUES (:id, :org, :ws, 'portal', ARRAY['https://x.example'])",
            **one,
        )
        for name, origins_sql in (
            ("", "ARRAY['https://x.example']"),
            ("x" * 101, "ARRAY['https://x.example']"),
        ):
            refused(
                "ck_embed_keys_name",
                "INSERT INTO embed_keys (id, org_id, workspace_id, name, origins) "
                f"VALUES (:id, :org, :ws, :name, {origins_sql})",
                name=name,
                **one,
            )
        for origins_sql in ("ARRAY[]::text[]", "array_fill('https://x.example'::text, ARRAY[11])"):
            refused(
                "ck_embed_keys_origins",
                "INSERT INTO embed_keys (id, org_id, workspace_id, name, origins) "
                f"VALUES (:id, :org, :ws, 'n', {origins_sql})",
                **one,
            )
        refused(
            "ck_embed_keys_revoked",
            "INSERT INTO embed_keys (id, org_id, workspace_id, name, origins, revoked_by) "
            "VALUES (:id, :org, :ws, 'n', ARRAY['https://x.example'], :user)",
            user=str(BOOTSTRAP_USER_ID),
            **one,
        )
        with engine.begin() as conn:
            # A key goes with its workspace.
            conn.execute(text("DELETE FROM workspaces WHERE id = :id"), {"id": other_ws})
            assert conn.execute(text("SELECT count(*) FROM embed_keys")).scalar_one() == 2

        migrate.downgrade(db_url, "0041")
        assert _current_revision(db_url) == "0041"
        assert "embed_keys" not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            assert conn.execute(function).all() == []
            # What 0041 brought is untouched.
            assert (
                conn.execute(
                    text("SELECT count(*) FROM pg_proc WHERE proname = 'tabayyun_api_token'")
                ).scalar_one()
                == 1
            )
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM embed_keys")).scalar_one() == 0
            assert conn.execute(may_call, {"role": "tabayyun_app"}).scalar_one() is True
            assert conn.execute(may_call, {"role": "public"}).scalar_one() is False
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0043_adds_asset_types_and_downgrades(db_url, fresh_schema):
    """0043 brings `asset_types` with the tenant policy and the app role's DML, a name that
    is unique within its workspace whatever the case and of 1 to 100 characters, a
    description of at most 500, empty thresholds and version 1 by default; and
    `series.asset_type_id`, indexed, which a deleted asset type leaves null. An asset type
    goes with its workspace.

    Its downgrade removes the column and the table; an upgrade brings them back empty."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    pump, other_ws = "00000000-0000-0000-0000-000000004301", "00000000-0000-0000-0000-000000004302"
    series = "00000000-0000-0000-0000-000000004303"
    may = text("SELECT has_table_privilege('tabayyun_app', 'asset_types', :p)")
    add = text("INSERT INTO asset_types (id, org_id, workspace_id, name) VALUES (:id, :org, :ws, :name)")

    def refused(match: str, statement: str, **params: object) -> None:
        with pytest.raises(IntegrityError, match=match), engine.begin() as conn:
            conn.execute(text(statement), params)

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        columns = {c["name"]: bool(c["nullable"]) for c in inspect(engine).get_columns("asset_types")}
        assert columns == {
            "id": False,
            "org_id": False,
            "workspace_id": False,
            "name": False,
            "description": True,
            "thresholds": False,
            "version": False,
            "created_at": False,
            "updated_at": False,
            "updated_by": True,
        }
        checks = {str(c["name"]) for c in inspect(engine).get_check_constraints("asset_types")}
        assert checks == {"ck_asset_types_name", "ck_asset_types_description"}
        [index] = [i for i in inspect(engine).get_indexes("asset_types") if i["unique"]]
        assert index["name"] == "uq_asset_types_workspace_id_lower_name"
        assert index["expressions"] == ["workspace_id", "lower(name)"]
        on_series = {c["name"]: bool(c["nullable"]) for c in inspect(engine).get_columns("series")}
        assert on_series["asset_type_id"] is True
        assert "ix_series_asset_type_id" in {i["name"] for i in inspect(engine).get_indexes("series")}
        [foreign] = [
            f for f in inspect(engine).get_foreign_keys("series") if f["referred_table"] == "asset_types"
        ]
        assert (foreign["name"], foreign["options"]) == (
            "fk_series_asset_type_id_asset_types",
            {"ondelete": "SET NULL"},
        )
        with engine.connect() as conn:
            [(name, command, using, check)] = conn.execute(
                text(
                    "SELECT policyname, cmd, qual, with_check FROM pg_policies "
                    "WHERE tablename = 'asset_types'"
                )
            ).all()
            assert (name, command) == ("tenant", "ALL")
            assert "org_id" in using and "app.org_id" in using and using == check
            secured = text("SELECT relrowsecurity FROM pg_class WHERE relname = 'asset_types'")
            assert conn.execute(secured).scalar_one() is True
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert conn.execute(may, {"p": privilege}).scalar_one() is True

        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO workspaces (id, org_id, name) VALUES (:id, :org, 'other')"),
                {"id": other_ws, **tenant},
            )
            conn.execute(add, {"id": pump, "name": "Pump pressure", **tenant})
            row = conn.execute(text("SELECT thresholds, version FROM asset_types WHERE id = :i"), {"i": pump})
            assert tuple(row.one()) == ({}, 1)
            # The same name in another workspace is free.
            conn.execute(
                add, {"id": str(uuid.uuid4()), "name": "pump pressure", "org": tenant["org"], "ws": other_ws}
            )
            conn.execute(
                text(
                    "INSERT INTO sources (org_id, workspace_id, id, type, name) "
                    "VALUES (:org, :ws, :id, 'upload', 's')"
                ),
                {"id": series, **tenant},
            )
            conn.execute(
                text(
                    "INSERT INTO series "
                    "(org_id, workspace_id, id, source_id, external_id, name, asset_type_id) "
                    "VALUES (:org, :ws, :id, :id, 'x', 'x', :type)"
                ),
                {"id": series, "type": pump, **tenant},
            )
        one = {"id": str(uuid.uuid4()), **tenant}
        refused("uq_asset_types_workspace_id_lower_name", add.text, name="PUMP PRESSURE", **one)
        for name in ("", "x" * 101):
            refused("ck_asset_types_name", add.text, name=name, **one)
        refused(
            "ck_asset_types_description",
            "INSERT INTO asset_types (id, org_id, workspace_id, name, description) "
            "VALUES (:id, :org, :ws, 'n', :d)",
            d="x" * 501,
            **one,
        )
        refused(
            "fk_series_asset_type_id_asset_types",
            "UPDATE series SET asset_type_id = :type WHERE id = :series",
            type=str(uuid.uuid4()),
            series=series,
        )
        with engine.begin() as conn:
            # An asset type goes with its workspace; a deleted one leaves its series without.
            conn.execute(text("DELETE FROM workspaces WHERE id = :id"), {"id": other_ws})
            assert conn.execute(text("SELECT count(*) FROM asset_types")).scalar_one() == 1
            conn.execute(text("DELETE FROM asset_types WHERE id = :id"), {"id": pump})
            left = conn.execute(text("SELECT asset_type_id FROM series WHERE id = :id"), {"id": series})
            assert left.scalar_one() is None
            conn.execute(add, {"id": pump, "name": "Pump pressure", **tenant})
            conn.execute(
                text("UPDATE series SET asset_type_id = :t WHERE id = :id"), {"t": pump, "id": series}
            )

        migrate.downgrade(db_url, "0042")
        assert _current_revision(db_url) == "0042"
        assert "asset_types" not in inspect(engine).get_table_names()
        assert "asset_type_id" not in {c["name"] for c in inspect(engine).get_columns("series")}
        with engine.connect() as conn:
            # The series stays, and what 0042 brought is untouched.
            assert conn.execute(text("SELECT count(*) FROM series")).scalar_one() == 1
            assert "embed_keys" in inspect(engine).get_table_names()
        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM asset_types")).scalar_one() == 0
            assert conn.execute(text("SELECT asset_type_id FROM series")).scalar_one() is None
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert conn.execute(may, {"p": privilege}).scalar_one() is True
        migrate.check(db_url)
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0044_replaces_the_reaper_by_one_that_reads_the_queue_and_downgrades(db_url, fresh_schema):
    """0044 gives the reaper a second argument and lets it leave a run whose job waits for
    recovery (spec 091). It is one function, the app role's alone to call, also with one
    argument as a worker of the release before calls it; the downgrade puts the function of
    0016 back, with its grants."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    functions = text(
        "SELECT pg_get_function_identity_arguments(oid) AS args, prosecdef, prosrc FROM pg_proc "
        "WHERE proname = 'tabayyun_reap_stale_runs'"
    )
    may_call = text("SELECT has_function_privilege(:role, :f, 'EXECUTE')")

    def grants(conn, signature: str) -> tuple[bool, bool]:
        return (
            conn.execute(may_call, {"role": "tabayyun_app", "f": signature}).scalar_one(),
            conn.execute(may_call, {"role": "public", "f": signature}).scalar_one(),
        )

    try:
        with engine.connect() as conn:
            [function] = conn.execute(functions).all()
            assert function.args == "older_than interval, quiet_after interval" and function.prosecdef
            assert (
                "procrastinate_jobs" in function.prosrc and "pg_notify('tabayyun_events'" in function.prosrc
            )
            assert grants(conn, "tabayyun_reap_stale_runs(interval, interval)") == (True, False)
        # The app login calls it with two arguments and with one; it cannot read the queue's
        # worker table through anything but its own grants, and needs none for this call.
        app = create_engine(app_url(db_url))
        try:
            with app.begin() as conn:
                assert (
                    conn.execute(text("SELECT tabayyun_reap_stale_runs(interval '30 minutes')")).scalar() == 0
                )
                two = text("SELECT tabayyun_reap_stale_runs(interval '30 minutes', interval '30 seconds')")
                assert conn.execute(two).scalar() == 0
        finally:
            app.dispose()
        migrate.downgrade(db_url, "0043")
        assert _current_revision(db_url) == "0043"
        with engine.connect() as conn:
            [function] = conn.execute(functions).all()
            assert function.args == "older_than interval" and function.prosecdef
            assert "procrastinate_jobs" not in function.prosrc and "pg_notify" in function.prosrc
            assert grants(conn, "tabayyun_reap_stale_runs(interval)") == (True, False)
        migrate.upgrade(db_url, "head", timescale="auto", app_database_url=app_url(db_url))
        with engine.connect() as conn:
            assert [f.args for f in conn.execute(functions)] == ["older_than interval, quiet_after interval"]
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0045_takes_the_three_new_source_types_and_its_downgrade_keeps_their_sources(db_url, fresh_schema):
    """0045 lets `sources.type` be `clickhouse`, `cognite` or `sitewise` (spec 092) and still
    refuses other values. Its downgrade puts the check of 0008 back without validating it:
    a source of a new type stays, no new one can be written, and the upgrade validates again."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    tenant = {"org": str(DEFAULT_ORG_ID), "ws": str(DEFAULT_WORKSPACE_ID)}
    add = text(
        "INSERT INTO sources (id, org_id, workspace_id, type, name) "
        "VALUES (gen_random_uuid(), :org, :ws, :type, :name)"
    )
    validated = text("SELECT convalidated FROM pg_constraint WHERE conname = 'ck_sources_type'")
    new_types = ("clickhouse", "cognite", "sitewise")

    def check() -> str:
        found = {c["name"]: c["sqltext"] for c in inspect(engine).get_check_constraints("sources")}
        return str(found["ck_sources_type"])

    try:
        assert _current_revision(db_url) == migrate.head_revision()
        assert all(word in check() for word in ("upload", "csv_dir", "pi_web_api", "opc_ua", "synthetic"))
        with engine.begin() as conn:
            for kind in new_types:
                conn.execute(add, {"type": kind, "name": kind, **tenant})
            assert conn.execute(validated).scalar_one() is True
        with pytest.raises(IntegrityError, match="ck_sources_type"), engine.begin() as conn:
            conn.execute(add, {"type": "influxdb", "name": "other", **tenant})

        migrate.downgrade(db_url, "0044")
        assert _current_revision(db_url) == "0044"
        assert not any(word in check() for word in new_types)
        with engine.connect() as conn:
            assert conn.execute(validated).scalar_one() is False
            kept = conn.execute(text("SELECT type FROM sources ORDER BY type")).scalars().all()
            assert kept == list(new_types)
        with pytest.raises(IntegrityError, match="ck_sources_type"), engine.begin() as conn:
            conn.execute(add, {"type": "clickhouse", "name": "second", **tenant})
        with engine.begin() as conn:
            conn.execute(add, {"type": "synthetic", "name": "syn", **tenant})

        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        with engine.begin() as conn:
            assert conn.execute(validated).scalar_one() is True
            conn.execute(add, {"type": "clickhouse", "name": "second", **tenant})
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0046_adds_the_audit_purge_functions_and_its_downgrade_drops_them(db_url, fresh_schema):
    """0046 brings the two functions of the audit log's retention (spec 094): owner's,
    `SECURITY DEFINER`, a pinned search path, callable by the app role and not by PUBLIC.
    It changes no privilege on `audit_events` and touches no row; its downgrade drops both
    functions and leaves the events."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    names = ("tabayyun_orgs_with_audit_before", "tabayyun_purge_audit_events")
    functions = text(
        "SELECT proname, prosecdef, proconfig, pg_get_function_identity_arguments(oid) AS args, "
        "       pg_get_function_result(oid) AS result, "
        "       has_function_privilege('tabayyun_app', oid, 'EXECUTE') AS app, "
        "       has_function_privilege('public', oid, 'EXECUTE') AS public "
        "  FROM pg_proc WHERE proname = ANY(:names) ORDER BY proname"
    )
    may = text("SELECT has_table_privilege('tabayyun_app', 'audit_events', :p)")
    count = text("SELECT count(*) FROM audit_events")

    def privileges(conn: Connection) -> dict[str, bool]:
        return {
            p: bool(conn.execute(may, {"p": p}).scalar_one())
            for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
        }

    append_only = {"SELECT": True, "INSERT": True, "UPDATE": False, "DELETE": False, "TRUNCATE": False}
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO audit_events (id, org_id, action, target_type, target_id, created_at) "
                    "VALUES (gen_random_uuid(), :org, 'team.created', 'team', 'x', "
                    "        now() - interval '2 years')"
                ),
                {"org": str(DEFAULT_ORG_ID)},
            )
        with engine.connect() as conn:
            found = conn.execute(functions, {"names": list(names)}).all()
            assert [(f.proname, f.args, f.result) for f in found] == [
                ("tabayyun_orgs_with_audit_before", "p_before timestamp with time zone", "SETOF uuid"),
                ("tabayyun_purge_audit_events", "p_org uuid, p_before timestamp with time zone", "bigint"),
            ]
            for f in found:
                assert (f.prosecdef, f.proconfig, f.app, f.public) == (
                    True,
                    ["search_path=public, pg_temp"],
                    True,
                    False,
                ), f.proname
            assert privileges(conn) == append_only

        migrate.downgrade(db_url, "0045")
        assert _current_revision(db_url) == "0045"
        with engine.connect() as conn:
            assert conn.execute(functions, {"names": list(names)}).all() == []
            assert privileges(conn) == append_only
            assert conn.execute(count).scalar_one() == 1

        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        with engine.connect() as conn:
            assert len(conn.execute(functions, {"names": list(names)}).all()) == 2
            assert privileges(conn) == append_only
            assert conn.execute(count).scalar_one() == 1
    finally:
        engine.dispose()
        fresh_schema("auto")


def test_0047_adds_the_licence_state_and_the_seat_limit_and_its_downgrade_restores_0006(db_url, fresh_schema):
    """0047 (spec 095): the table of the last licence state, read-only to the app role; the
    functions that record a state and count the install's usage (owner's, `SECURITY DEFINER`,
    a pinned search path, callable by the app role and not by PUBLIC); and the invitation
    function with the seat limit. Without the setting `tabayyun.max_seats` that function
    accepts as the one of 0006 did. The downgrade drops the table and the two functions and
    puts the function of 0006 back; no tenant row is touched either way."""
    fresh_schema("auto")
    engine = create_engine(db_url)
    names = ("tabayyun_licence_usage", "tabayyun_record_licence_state")
    functions = text(
        "SELECT proname, prosecdef, proconfig, pg_get_function_identity_arguments(oid) AS args, "
        "       pg_get_function_result(oid) AS result, "
        "       has_function_privilege('tabayyun_app', oid, 'EXECUTE') AS app, "
        "       has_function_privilege('public', oid, 'EXECUTE') AS public "
        "  FROM pg_proc WHERE proname = ANY(:names) ORDER BY proname"
    )
    accept = text(
        "SELECT prosrc, prosecdef, proconfig, has_function_privilege('tabayyun_app', oid, 'EXECUTE') AS app, "
        "       has_function_privilege('public', oid, 'EXECUTE') AS public "
        "  FROM pg_proc WHERE proname = 'tabayyun_accept_invitations'"
    )
    may = text("SELECT has_table_privilege('tabayyun_app', 'licence_state', :p)")
    invitee, second = uuid.uuid4(), uuid.uuid4()

    def invite(conn: Connection, user: uuid.UUID, email: str) -> None:
        conn.execute(
            text("INSERT INTO users (id, email, display_name) VALUES (:id, :email, :email)"),
            {"id": user, "email": email},
        )
        conn.execute(
            text(
                "INSERT INTO invitations (id, org_id, email, org_role, invited_by, expires_at) "
                "VALUES (gen_random_uuid(), :org, :email, 'member', :by, now() + interval '1 day')"
            ),
            {"org": str(DEFAULT_ORG_ID), "email": email, "by": str(BOOTSTRAP_USER_ID)},
        )

    def joined(conn: Connection, user: uuid.UUID) -> int:
        return len(conn.execute(text("SELECT * FROM tabayyun_accept_invitations(:u)"), {"u": user}).all())

    try:
        with engine.connect() as conn:
            found = conn.execute(functions, {"names": list(names)}).all()
            assert [(f.proname, f.args, f.result) for f in found] == [
                ("tabayyun_licence_usage", "", "TABLE(series bigint, seats bigint, invited bigint)"),
                (
                    "tabayyun_record_licence_state",
                    "p_state text, p_licence_id text, p_key_id text, p_expires_at timestamp with time zone",
                    "boolean",
                ),
            ]
            for f in found:
                assert (f.prosecdef, f.proconfig, f.app, f.public) == (
                    True,
                    ["search_path=public, pg_temp"],
                    True,
                    False,
                ), f.proname
            replaced = conn.execute(accept).one()
            assert "tabayyun.max_seats" in replaced.prosrc
            assert (replaced.prosecdef, replaced.proconfig, replaced.app, replaced.public) == (
                True,
                ["search_path=public, pg_temp"],
                True,
                False,
            )
            # Read by the app role, written through the function only.
            assert {
                p: bool(conn.execute(may, {"p": p}).scalar_one())
                for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
            } == {"SELECT": True, "INSERT": False, "UPDATE": False, "DELETE": False, "TRUNCATE": False}
            assert conn.execute(text("SELECT count(*) FROM licence_state")).scalar_one() == 0
            # A fresh install: no series, no seat (the bootstrap user holds none), no invitation.
            assert tuple(conn.execute(text("SELECT * FROM tabayyun_licence_usage()")).one()) == (0, 0, 0)

        with engine.begin() as conn:
            invite(conn, invitee, "invitee@example.test")
            assert tuple(conn.execute(text("SELECT * FROM tabayyun_licence_usage()")).one()) == (0, 0, 1)
            # The table takes one row and a known state only.
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(text("INSERT INTO licence_state (state) VALUES ('splendid')"))
            conn.execute(text("INSERT INTO licence_state (state) VALUES ('valid')"))
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(text("INSERT INTO licence_state (state) VALUES ('expired')"))
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(text("INSERT INTO licence_state (singleton, state) VALUES (false, 'expired')"))
            conn.execute(text("DELETE FROM licence_state"))
        with engine.begin() as conn:
            # No limit told: accepted as the function of 0006 accepted it.
            assert joined(conn, invitee) == 1
            assert tuple(conn.execute(text("SELECT * FROM tabayyun_licence_usage()")).one()) == (0, 1, 0)

        migrate.downgrade(db_url, "0046")
        assert _current_revision(db_url) == "0046"
        with engine.begin() as conn:
            assert conn.execute(functions, {"names": list(names)}).all() == []
            assert "licence_state" not in inspect(conn).get_table_names()
            restored = conn.execute(accept).one()
            assert "tabayyun.max_seats" not in restored.prosrc
            assert (restored.prosecdef, restored.app, restored.public) == (True, True, False)
            # The membership made above stays; the function of 0006 knows no limit.
            assert (
                conn.execute(
                    text("SELECT count(*) FROM org_memberships WHERE user_id = :u"), {"u": invitee}
                ).scalar_one()
                == 1
            )
            invite(conn, second, "second@example.test")
            conn.execute(text("SELECT set_config('tabayyun.max_seats', '1', true)"))
            assert joined(conn, second) == 1

        migrate.upgrade(db_url, "head", timescale="auto")
        assert _current_revision(db_url) == migrate.head_revision()
        with engine.connect() as conn:
            assert len(conn.execute(functions, {"names": list(names)}).all()) == 2
            assert "tabayyun.max_seats" in conn.execute(accept).one().prosrc
            assert conn.execute(text("SELECT count(*) FROM licence_state")).scalar_one() == 0
            assert tuple(conn.execute(text("SELECT * FROM tabayyun_licence_usage()")).one()) == (0, 2, 0)
    finally:
        engine.dispose()
        fresh_schema("auto")
