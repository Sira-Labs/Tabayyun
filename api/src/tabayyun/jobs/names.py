"""Queue and task names shared by the API (which enqueues) and the worker (which runs)."""

# The partitions of the run queue (spec 091) are named where the settings validate them.
from tabayyun.settings import MAX_RUN_PARTITIONS, PARTITION_QUEUES, partition_queue

__all__ = ["MAX_RUN_PARTITIONS", "PARTITION_QUEUES", "partition_queue"]

RUNS_QUEUE = "runs"
MAINTENANCE_QUEUE = "maintenance"
MAIL_QUEUE = "mail"
FETCH_QUEUE = "fetch"
# Runs with an enabled plugin check (spec 046): served by a worker that has the plugins.
PLUGINS_QUEUE = "plugins"
QUEUES = (RUNS_QUEUE, MAINTENANCE_QUEUE, MAIL_QUEUE, FETCH_QUEUE, PLUGINS_QUEUE)
RUN_CHECKS_TASK = "tabayyun.run_checks"
REAP_STALE_RUNS_TASK = "tabayyun.reap_stale_runs"
SEND_INVITATION_TASK = "tabayyun.send_invitation_email"
PRUNE_RATE_LIMITS_TASK = "tabayyun.prune_rate_limits"
FETCH_WINDOW_TASK = "tabayyun.fetch_window"
CHECK_SOURCE_TASK = "tabayyun.check_source"
INGEST_SOURCE_TASK = "tabayyun.ingest_source"
POLL_SOURCES_TASK = "tabayyun.poll_sources"
PRUNE_SOURCE_FETCHES_TASK = "tabayyun.prune_source_fetches"
RUN_DUE_SUITES_TASK = "tabayyun.run_due_suites"
PROFILE_SERIES_TASK = "tabayyun.profile_series"
REFRESH_BASELINES_TASK = "tabayyun.refresh_baselines"
REOPEN_EXPIRED_MUTES_TASK = "tabayyun.reopen_expired_mutes"
DELIVER_ALERT_TASK = "tabayyun.deliver_alert"
REQUEUE_STUCK_ALERTS_TASK = "tabayyun.requeue_stuck_alerts"
APPLY_REPAIR_TASK = "tabayyun.apply_repair"
RESCORE_CORRECTED_TASK = "tabayyun.rescore_corrected"
PUBLISH_CORRECTION_TASK = "tabayyun.publish_correction"
PUBLISH_SERIES_TASK = "tabayyun.publish_series"
SUGGEST_THRESHOLDS_TASK = "tabayyun.suggest_thresholds"
EXPIRE_SHARES_TASK = "tabayyun.expire_shares"
RUN_DUE_REPORTS_TASK = "tabayyun.run_due_reports"
GENERATE_REPORT_TASK = "tabayyun.generate_report"
SEND_REPORT_TASK = "tabayyun.send_report_email"
RUN_DUE_REPAIR_FLOWS_TASK = "tabayyun.run_due_repair_flows"
RUN_REPAIR_FLOW_TASK = "tabayyun.run_repair_flow"
REQUEUE_STALLED_JOBS_TASK = "tabayyun.requeue_stalled_jobs"
PURGE_AUDIT_EVENTS_TASK = "tabayyun.purge_audit_events"
LICENCE_EXPIRING_TASK = "tabayyun.licence_expiring"
# Postgres application_name prefix of the worker's connections; the suffix after "/" is the
# commit it runs, which /api/version lists (see `worker_application_name`).
WORKER_APPLICATION_NAME = "tabayyun-worker"
