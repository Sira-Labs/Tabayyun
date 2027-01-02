"""Procrastinate tasks: run execution and the stale-run reaper (spec 002), invitation email
(spec 014), connector fetches, checks, polling and their pruning (spec 021), scans of
file-drop sources (spec 026), and corrections with their re-scoring and publication (specs
035, 036, 038), threshold suggestions (spec 039), the end of expired shares (spec 040), and
quality reports: the tick, making an issue and its email (spec 048), the recovery of the
jobs of a dead worker (spec 091), the retention of the audit log (spec 094), and the daily
word on a licence that is about to end (spec 095).

A job may run a second time: `requeue_stalled_jobs` puts the jobs of a worker that died back
in the queue. What each task does then is listed in `docs/specs/091-multi-node-workers-and-flight.md`;
the tasks that must know it ask `attempt.again()`. The `queue` of the tasks on the run queue
is where a job goes by default: the services defer them to the workspace's partition
(`jobs.partitions.run_queue`)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import structlog
from procrastinate import JobContext, RetryStrategy
from sqlalchemy.exc import SQLAlchemyError

from tabayyun.alerts import delivery as alert_delivery
from tabayyun.db import for_org
from tabayyun.db.models import DEFAULT_ORG_ID
from tabayyun.jobs import app, attempt, recovery, runtime
from tabayyun.jobs.names import (
    APPLY_REPAIR_TASK,
    CHECK_SOURCE_TASK,
    DELIVER_ALERT_TASK,
    EXPIRE_SHARES_TASK,
    FETCH_QUEUE,
    FETCH_WINDOW_TASK,
    GENERATE_REPORT_TASK,
    INGEST_SOURCE_TASK,
    LICENCE_EXPIRING_TASK,
    MAIL_QUEUE,
    MAINTENANCE_QUEUE,
    POLL_SOURCES_TASK,
    PROFILE_SERIES_TASK,
    PRUNE_RATE_LIMITS_TASK,
    PRUNE_SOURCE_FETCHES_TASK,
    PUBLISH_CORRECTION_TASK,
    PUBLISH_SERIES_TASK,
    PURGE_AUDIT_EVENTS_TASK,
    REAP_STALE_RUNS_TASK,
    REFRESH_BASELINES_TASK,
    REOPEN_EXPIRED_MUTES_TASK,
    REQUEUE_STALLED_JOBS_TASK,
    REQUEUE_STUCK_ALERTS_TASK,
    RESCORE_CORRECTED_TASK,
    RUN_CHECKS_TASK,
    RUN_DUE_REPAIR_FLOWS_TASK,
    RUN_DUE_REPORTS_TASK,
    RUN_DUE_SUITES_TASK,
    RUN_REPAIR_FLOW_TASK,
    RUNS_QUEUE,
    SEND_INVITATION_TASK,
    SEND_REPORT_TASK,
    SUGGEST_THRESHOLDS_TASK,
)
from tabayyun.mail import MailError, SmtpConfig
from tabayyun.services import (
    baselines,
    corrections,
    execution,
    fetches,
    ingest,
    publishing,
    rate_limits,
    repair_flows,
    reports,
    rescoring,
    shares,
    suggestions,
    suites,
    triage,
)
from tabayyun.services import runs as runs_service
from tabayyun.services.admin import invitations, retention
from tabayyun.settings import get_settings

log = structlog.get_logger()

# The day this process last logged `licence.skipped` for a feature's tick (spec 095): the
# ticks run every minute, the line is written once a day.
_skip_logged: dict[str, date] = {}


def licensed(feature: str) -> bool:
    """Whether a periodic tick of an optional feature does its work (spec 095): always with
    licensing off; otherwise by the licence, and a tick that is skipped logs
    `licence.skipped` once a day per feature in this process."""
    status = runtime.licence().status()
    if status.allows_feature(feature):
        return True
    today = runs_service.utc_now().date()
    if _skip_logged.get(feature) != today:
        _skip_logged[feature] = today
        log.warning("licence.skipped", feature=feature, state=status.state)
    return False


@app.task(queue=RUNS_QUEUE, name=RUN_CHECKS_TASK, retry=False)
async def run_checks_job(run_id: str, org_id: str | None = None) -> None:
    """Execute one queued run (upload or dataset); a failure is recorded on the run, never retried.

    Every transaction runs in the run's org (spec 007). A job queued before 0004 carries no
    org and belongs to the default org, which held all data then. A run with an enabled plugin
    check is deferred to the `plugins` queue instead of this task's own (spec 046), so that a
    worker which has the plugins takes it.

    Run again after its worker died (spec 091): a run that finished is left alone, one left
    `running` starts from the beginning.
    """
    org = DEFAULT_ORG_ID if org_id is None else uuid.UUID(org_id)
    factory = for_org(runtime.session_factory(), org)
    # The checks a licence does not allow are skipped, never a reason to fail (spec 095).
    # With licensing off the executor is called exactly as before that spec.
    licence = runtime.licence().status()
    licensed_run = {"licence": licence} if licence.enforced else {}
    # Alerts on what the run stored are evaluated here and delivered by `deliver_alert`.
    await execution.execute(
        factory,
        uuid.UUID(run_id),
        runtime.run_cache(),
        runtime.run_fetch(),
        alert_delivery.Dispatch(),
        runtime.plugin_deps(),
        restart=attempt.again(),
        **licensed_run,
    )


@app.periodic(cron="* * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=REQUEUE_STALLED_JOBS_TASK, retry=False)
async def requeue_stalled_jobs(timestamp: int) -> None:
    """Every minute: the jobs of workers that sent no heartbeat for
    `TABAYYUN_WORKER_STALLED_AFTER_S` go back to the queue and those workers are pruned;
    a queue whose oldest job waits longer than `TABAYYUN_QUEUE_UNSERVED_AFTER_S` is logged
    (spec 091, `jobs.recovery`)."""
    settings = get_settings()
    done = await recovery.requeue_stalled(
        app,
        stalled_after_s=float(settings.worker_stalled_after_s),
        unserved_after_s=float(settings.queue_unserved_after_s),
    )
    if done.requeued or done.pruned_workers:
        log.info(
            "jobs.recovery", requeued=len(done.requeued), pruned=len(done.pruned_workers), tick=timestamp
        )


@app.periodic(cron="*/10 * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=REAP_STALE_RUNS_TASK, retry=False)
async def reap_stale_runs(timestamp: int) -> None:
    """Every 10 minutes: runs `running` for longer than the stale limit become `failed`,
    except those whose job waits for the recovery of a dead worker or for its restart
    (spec 091, `runs.reap_stale_runs`)."""
    reaped = await runs_service.reap_stale_runs(runtime.session_factory())
    if reaped:
        log.warning("runs.reaped", count=reaped, tick=timestamp)


@app.periodic(cron="*/10 * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=PRUNE_RATE_LIMITS_TASK, retry=False)
async def prune_rate_limits(timestamp: int) -> None:
    """Every 10 minutes: drop rate-limit windows older than a day (spec 015)."""
    pruned = await rate_limits.prune(runtime.session_factory())
    if pruned:
        log.info("rate.pruned", count=pruned, tick=timestamp)


MAIL_ATTEMPTS = 3


@app.task(
    queue=MAIL_QUEUE,
    name=SEND_INVITATION_TASK,
    pass_context=True,
    retry=RetryStrategy(max_attempts=MAIL_ATTEMPTS, exponential_wait=30, retry_exceptions=[MailError]),
)
async def send_invitation_email(context: JobContext, invitation_id: str, org_id: str) -> None:
    """Send an invitation's email; three attempts with exponential backoff, the last one
    recorded. A job that runs again after the email went out (its worker died after the
    send was recorded, spec 091) sends nothing."""
    settings = get_settings()
    config = SmtpConfig.from_settings(settings)
    if config is None:
        # The api queued it with its own settings; this worker has none, so it will not go out.
        log.warning("mail.not_configured", invitation_id=invitation_id)
        await invitations.mark_not_configured(
            for_org(runtime.session_factory(), uuid.UUID(org_id)), uuid.UUID(invitation_id)
        )
        return
    await invitations.deliver(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        config,
        uuid.UUID(invitation_id),
        public_url=settings.public_url,
        final_attempt=context.job.attempts + 1 >= MAIL_ATTEMPTS,
        again=context.job.attempts > 0,
    )


FETCH_ATTEMPTS = 5


@app.task(
    queue=FETCH_QUEUE,
    name=FETCH_WINDOW_TASK,
    pass_context=True,
    retry=RetryStrategy(
        max_attempts=FETCH_ATTEMPTS, exponential_wait=10, retry_exceptions=[fetches.RetryableFetchError]
    ),
)
async def fetch_window(context: JobContext, fetch_id: str, org_id: str) -> None:
    """Fill a source's coverage gaps (spec 021); retryable errors are retried with backoff.

    Deferred with the lock `source:<id>`, so one fetch per source runs at a time. A fetch
    that is `running` when its job runs again was left by a dead worker (an ordinary retry
    finds it `partial`) and goes on from the coverage (spec 091).
    """
    factory = for_org(runtime.session_factory(), uuid.UUID(org_id))
    outcome = await fetches.execute_fetch(
        factory, runtime.fetch_deps(), uuid.UUID(fetch_id), resume=context.job.attempts > 0
    )
    final = context.job.attempts + 1 >= FETCH_ATTEMPTS
    if outcome is not None and outcome.retryable and not final:
        raise fetches.RetryableFetchError(outcome.error or "retryable")


@app.task(queue=FETCH_QUEUE, name=CHECK_SOURCE_TASK, retry=False)
async def check_source(fetch_id: str, org_id: str) -> None:
    """A check, point search or metadata import of a source (specs 021, 022); not retried.
    Run again after its worker died, one left `running` is done from the beginning."""
    factory = for_org(runtime.session_factory(), uuid.UUID(org_id))
    await fetches.execute_task(factory, runtime.fetch_deps(), uuid.UUID(fetch_id), resume=attempt.again())


@app.task(queue=FETCH_QUEUE, name=INGEST_SOURCE_TASK, retry=False)
async def ingest_source(fetch_id: str, org_id: str) -> None:
    """Scan a file-drop source's folder (spec 026); not retried, the next poll scans again.

    Deferred with the lock `source:<id>`, so one job per source runs at a time. Run again
    after its worker died, a scan left `running` is done again; ingested files are skipped.
    """
    factory = for_org(runtime.session_factory(), uuid.UUID(org_id))
    await ingest.execute_ingest(factory, runtime.fetch_deps(), uuid.UUID(fetch_id), resume=attempt.again())


@app.periodic(cron="* * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=POLL_SOURCES_TASK, retry=False)
async def poll_sources(timestamp: int) -> None:
    """Every minute: a poll fetch (spec 021), or a scan for a file-drop source (spec 026), for each
    enabled source whose interval has passed."""
    now = runs_service.utc_now()
    due = await fetches.claim_due_sources(runtime.session_factory(), now)
    for source_id, org, _workspace in due:
        await fetches.queue_poll(for_org(runtime.session_factory(), org), source_id, now)
    if due:
        log.info("sources.polled", count=len(due), tick=timestamp)


@app.periodic(cron="* * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=RUN_DUE_SUITES_TASK, retry=False)
async def run_due_suites(timestamp: int) -> None:
    """Every minute: a run for each check suite whose schedule is due (spec 027)."""
    started = await suites.fire_due_suites(runtime.session_factory(), runs_service.utc_now())
    if started:
        log.info("suites.fired", count=len(started), tick=timestamp)


@app.periodic(cron="*/5 * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=REOPEN_EXPIRED_MUTES_TASK, retry=False)
async def reopen_expired_mutes(timestamp: int) -> None:
    """Every five minutes: open the muted findings whose end has passed (spec 029)."""
    reopened = await triage.reopen_expired_mutes(runtime.session_factory(), runs_service.utc_now())
    if reopened:
        log.info("findings.mutes_expired", count=reopened, tick=timestamp)


@app.periodic(cron="*/15 * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=EXPIRE_SHARES_TASK, retry=False)
async def expire_shares(timestamp: int) -> None:
    """Every 15 minutes: end the shares that have expired and those whose series is gone, and
    clear their hashes (spec 040). The doors refuse an expired share before this has run."""
    ended = await shares.expire_shares(runtime.session_factory(), runs_service.utc_now())
    if ended:
        log.info("shares.expired", count=ended, tick=timestamp)


@app.periodic(cron="37 * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=REFRESH_BASELINES_TASK, retry=False)
async def refresh_baselines(timestamp: int) -> None:
    """Every hour: queue a baseline job for the series not refreshed in the last day (spec 028)."""
    queued = await baselines.queue_due(runtime.session_factory(), runs_service.utc_now())
    if queued:
        log.info("baselines.queued", count=queued, tick=timestamp)


@app.task(queue=MAINTENANCE_QUEUE, name=PROFILE_SERIES_TASK, retry=False)
async def profile_series(series_id: str, org_id: str, trigger: str = "schedule") -> None:
    """Compute one series' baseline (spec 028); not retried, the next day's job tries again.

    Deferred with the lock `baselines`, so these jobs run one after another.
    """
    await baselines.compute_baseline(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        runtime.run_cache(),
        uuid.UUID(series_id),
        trigger="manual" if trigger == "manual" else "schedule",
        max_rows=get_settings().baseline_max_rows,
    )


@app.periodic(cron="17 * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=PRUNE_SOURCE_FETCHES_TASK, retry=False)
async def prune_source_fetches(timestamp: int) -> None:
    """Hourly: drop fetch history older than 30 days (spec 021)."""
    pruned = await fetches.prune(runtime.session_factory())
    if pruned:
        log.info("fetches.pruned", count=pruned, tick=timestamp)


@app.task(
    queue=MAIL_QUEUE,
    name=DELIVER_ALERT_TASK,
    pass_context=True,
    retry=RetryStrategy(
        max_attempts=alert_delivery.ATTEMPTS,
        exponential_wait=30,
        retry_exceptions=[alert_delivery.DeliveryError],
    ),
)
async def deliver_alert(context: JobContext, notification_id: str, org_id: str) -> None:
    """Send one alert notification when it is due (spec 031); three attempts with a growing
    pause, and the last failure stays on the notification."""
    await alert_delivery.deliver(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        uuid.UUID(notification_id),
        runtime.alert_deps(),
        final_attempt=context.job.attempts + 1 >= alert_delivery.ATTEMPTS,
    )


@app.periodic(cron="*/5 * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=REQUEUE_STUCK_ALERTS_TASK, retry=False)
async def requeue_stuck_alerts(timestamp: int) -> None:
    """Every five minutes: notifications a lost worker left `sending` are queued again (spec 031)."""
    requeued = await alert_delivery.requeue_stuck(runtime.session_factory())
    if requeued:
        log.warning("alerts.requeued", count=requeued, tick=timestamp)


@app.task(queue=RUNS_QUEUE, name=APPLY_REPAIR_TASK, retry=False)
async def apply_repair(correction_id: str, org_id: str) -> None:
    """Compute one proposed correction (spec 035); a failure is recorded on it, never retried.
    Run again after its worker died, a correction still `proposed` fails (`WORKER_LOST`)."""
    await corrections.compute(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        uuid.UUID(correction_id),
        runtime.run_cache(),
        get_settings().correction_max_rows,
        again=attempt.again(),
    )


@app.task(queue=RUNS_QUEUE, name=RESCORE_CORRECTED_TASK, retry=False)
async def rescore_corrected(series_id: str, org_id: str) -> None:
    """Score a series' corrected layer beside its raw one after an approval (spec 036); when
    there is nothing to score the reason is logged, and it is never retried."""
    await rescoring.rescore(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        uuid.UUID(series_id),
        runtime.run_cache(),
        get_settings().correction_max_rows,
    )


@app.task(queue=RUNS_QUEUE, name=PUBLISH_CORRECTION_TASK, retry=False)
async def publish_correction(correction_id: str, org_id: str) -> None:
    """After an approval, write the series' corrected layer to every enabled publish target
    of its workspace (spec 038); a failure is recorded on its publication, never retried.
    Run again after its worker died, it finishes the publications that worker left queued
    and makes none twice."""
    await publishing.publish_correction(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        uuid.UUID(correction_id),
        runtime.publish_deps(),
        again=attempt.again(),
    )


@app.task(queue=RUNS_QUEUE, name=PUBLISH_SERIES_TASK, retry=False)
async def publish_series(publication_id: str, org_id: str) -> None:
    """Do one publication queued by hand (spec 038); a failure is recorded on it, never retried."""
    await publishing.publish(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        uuid.UUID(publication_id),
        runtime.publish_deps(),
    )


@app.periodic(cron="23 3 * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=SUGGEST_THRESHOLDS_TASK, retry=False)
async def suggest_thresholds(timestamp: int) -> None:
    """Once a day: bring each org's threshold suggestions in line with what people decided
    about its findings (spec 039), with the value that would loosen each check where one can
    be computed (spec 086); no suite is changed. Each org is done inside its own row-level security; one
    that fails is logged and the others still run. Not retried: tomorrow's run counts again."""
    settings = get_settings()
    now = runs_service.utc_now()
    plain = runtime.session_factory()
    window_days = settings.suggestion_window_days
    orgs = await suggestions.orgs_with_feedback(plain, now - timedelta(days=window_days))
    totals = {"inserted": 0, "updated": 0, "deleted": 0}
    failed = 0
    for org in orgs:
        try:
            counts = await suggestions.refresh(
                for_org(plain, org), now, window_days=window_days, min_signals=settings.suggestion_min_signals
            )
        except (SQLAlchemyError, OSError):
            failed += 1
            log.exception("suggestions.refresh_failed", org_id=str(org), tick=timestamp)
            continue
        for key in totals:
            totals[key] += counts[key]
    if failed or any(totals.values()):
        log.info("suggestions.done", orgs=len(orgs), failed=failed, tick=timestamp, **totals)


@app.periodic(cron="47 3 * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=PURGE_AUDIT_EVENTS_TASK, retry=False)
async def purge_audit_events(timestamp: int) -> None:
    """Once a day: remove each org's audit events older than `TABAYYUN_AUDIT_RETENTION_DAYS`
    and write one `audit.purged` event per org that lost any (spec 094). With the setting at
    0 it returns without a query. Not retried, and safe to run twice: the second run finds
    nothing older than the cutoff."""
    days = get_settings().audit_retention_days
    if days <= 0:
        return
    done = await retention.purge(runtime.session_factory(), days)
    log.info("audit.purge_done", orgs=done.orgs, removed=done.removed, failed=done.failed, tick=timestamp)


@app.periodic(cron="13 6 * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=LICENCE_EXPIRING_TASK, retry=False)
async def licence_expiring(timestamp: int) -> None:
    """Once a day: the log line `licence.expiring` while the licence is in its last 30 days
    or in its grace days (spec 095). Nothing is asked of the database, and with licensing
    off nothing is done. Not retried; a second run only writes the line again."""
    status = runtime.licence().status()
    if status.state not in ("expiring", "grace"):
        return
    expires = status.expires_at
    log.warning(
        "licence.expiring",
        state=status.state,
        id=status.licence_id,
        expires_at=None if expires is None else expires.isoformat(),
        days_left=status.days_left,
        grace_days=status.grace_days,
        tick=timestamp,
    )


@app.periodic(cron="* * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=RUN_DUE_REPORTS_TASK, retry=False)
async def run_due_reports(timestamp: int) -> None:
    """Every minute: a `generate_report` job for each report whose schedule is due (spec 048).
    Skipped while a licence does not name the feature `reports` (spec 095); the schedules
    are left as they are and fire again once it does."""
    if not licensed("reports"):
        return
    queued = await reports.fire_due_reports(runtime.session_factory(), runs_service.utc_now())
    if queued:
        log.info("reports.fired", count=len(queued), tick=timestamp)


@app.task(queue=MAINTENANCE_QUEUE, name=GENERATE_REPORT_TASK, retry=False)
async def generate_report(report_id: str, org_id: str) -> None:
    """Store the schedule's issue of one report and queue its email when it has recipients
    (spec 048). Not retried: a job that fails, or is lost with its worker, leaves that firing
    without an issue, and the next firing makes the next one. One window gets one issue, so
    a job that runs twice stores nothing the second time."""
    await reports.generate_scheduled(
        for_org(runtime.session_factory(), uuid.UUID(org_id)), uuid.UUID(report_id), runs_service.utc_now()
    )


@app.periodic(cron="* * * * *")
@app.task(queue=MAINTENANCE_QUEUE, name=RUN_DUE_REPAIR_FLOWS_TASK, retry=False)
async def run_due_repair_flows(timestamp: int) -> None:
    """Every minute: a run for each repair flow whose schedule is due (spec 059). Skipped
    while a licence does not name the feature `repair_flows` (spec 095)."""
    if not licensed("repair_flows"):
        return
    queued = await repair_flows.fire_due_flows(runtime.session_factory(), runs_service.utc_now())
    if queued:
        log.info("repair_flows.fired", count=len(queued), tick=timestamp)


@app.task(queue=RUNS_QUEUE, name=RUN_REPAIR_FLOW_TASK, retry=False)
async def run_repair_flow(run_id: str, org_id: str) -> None:
    """Run one flow from its run row to a terminal status (spec 059). Not retried: a run
    that fails is recorded as `failed` and the next firing makes the next run. Run again
    after its worker died, a run still `running` is recorded as `failed` (`worker lost`)."""
    await repair_flows.execute_run(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        uuid.UUID(run_id),
        runtime.run_cache(),
        runtime.publish_deps(),
        get_settings().correction_max_rows,
        again=attempt.again(),
    )


@app.task(
    queue=MAIL_QUEUE,
    name=SEND_REPORT_TASK,
    pass_context=True,
    retry=RetryStrategy(
        max_attempts=reports.MAIL_ATTEMPTS, exponential_wait=30, retry_exceptions=[MailError]
    ),
)
async def send_report_email(context: JobContext, issue_id: str, org_id: str) -> None:
    """Send a report issue's email with its PDF and CSV (spec 048); three attempts with
    exponential backoff as the invitation mail, the last failure recorded on the issue. An
    issue whose email is no longer `queued` is left alone, so a job that runs again after it
    was sent sends nothing."""
    settings = get_settings()
    await reports.deliver(
        for_org(runtime.session_factory(), uuid.UUID(org_id)),
        SmtpConfig.from_settings(settings),
        uuid.UUID(issue_id),
        public_url=settings.public_url,
        final_attempt=context.job.attempts + 1 >= reports.MAIL_ATTEMPTS,
    )
