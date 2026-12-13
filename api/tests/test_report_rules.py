"""What a report may be (spec 048): its fields, its schedule, its window, its file name, and
what its email says and carries. No database."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes, policy

import pytest

from report_content import content, empty_content, series_row
from tabayyun.alerts import rules as alert_rules
from tabayyun.db.models import ReportIssue
from tabayyun.jobs import app as jobs_app
from tabayyun.jobs.names import (
    GENERATE_REPORT_TASK,
    MAIL_QUEUE,
    MAINTENANCE_QUEUE,
    RUN_DUE_REPORTS_TASK,
    SEND_REPORT_TASK,
)
from tabayyun.mail import report_message
from tabayyun.services import overview, report_csv, report_pdf, reports, suites

SENDER = "Tabayyun <tabayyun@example.org>"


def data(**fields) -> reports.ReportData:
    return reports.ReportData(**({"name": "Plant A, weekly", "days": 7} | fields))


def refused(**fields) -> dict[str, str]:
    """The fields a report with `fields` is refused for, with their messages."""
    with pytest.raises(reports.ReportError) as err:
        reports.validate(data(**fields))
    return {e["field"]: e["message"] for e in err.value.errors}


def test_a_valid_report_is_stored_trimmed():
    source = uuid.uuid4()
    clean = reports.validate(
        data(
            name="  Plant A, weekly ",
            days=30,
            asset=" plant/a ",
            source_id=str(source),
            schedule=" 0  6 * * 1 ",
            recipients=[" Ops@Example.org ", "ops@example.org", "boss@example.org"],
        )
    )
    assert (clean.name, clean.days, clean.asset, clean.source_id) == (
        "Plant A, weekly",
        30,
        "plant/a",
        source,
    )
    assert clean.schedule == "0 6 * * 1" and clean.recipients == ["ops@example.org", "boss@example.org"]
    plain = reports.validate(data(asset="  ", recipients=[]))
    assert (plain.asset, plain.source_id, plain.schedule, plain.recipients) == (None, None, None, [])


@pytest.mark.parametrize(
    "name",
    ["", "   ", "x" * 121, "two\nlines", "nul\x00", "tab\there", "bell\x07", "\ud800", "line sep"],
)
def test_name_must_be_one_line_of_1_to_120_characters(name):
    assert set(refused(name=name)) == {"name"}


def test_a_name_of_120_characters_and_other_scripts_pass():
    assert reports.validate(data(name="x" * 120)).name == "x" * 120
    assert reports.validate(data(name="تقرير الجودة 😀")).name == "تقرير الجودة 😀"


@pytest.mark.parametrize("days", [0, 1, 8, 31, 365, -7, True, 7.5, "7", None])
def test_days_must_be_7_30_or_90(days):
    assert refused(days=days) == {"days": "must be one of 7, 30, 90"}


def test_asset_is_at_most_200_characters_on_one_line():
    assert reports.validate(data(asset="a" * 200)).asset == "a" * 200
    assert set(refused(asset="a" * 201)) == {"asset"}
    assert set(refused(asset="plant\x00")) == {"asset"} and set(refused(asset="a\nb")) == {"asset"}


def test_source_must_be_an_id():
    assert refused(source_id="scada") == {"source_id": "unknown source"}
    assert refused(source_id="\x00") == {"source_id": "unknown source"}


@pytest.mark.parametrize("schedule", ["0 6 * * 1", "30 2 1 * *", "59 23 * * *", "0 0 * * 1-5"])
def test_a_schedule_of_at_most_one_firing_a_day_passes(schedule):
    assert reports.validate(data(schedule=schedule)).schedule == schedule


@pytest.mark.parametrize(
    ("schedule", "message"),
    [
        ("0 */6 * * *", "must not fire more than once a day"),
        ("*/5 * * * *", "must not fire more than once a day"),
        ("0 6,18 * * 1", "must not fire more than once a day"),
        ("0,30 6 * * *", "must not fire more than once a day"),
        ("* * * * *", "must not fire more than once a day"),
        ("monday", "must be a cron expression of five fields, for example `5 * * * *`"),
        ("0 6 * * * *", "must be a cron expression of five fields, for example `5 * * * *`"),
        ("0 6 * * 1\x00", "must be a cron expression of five fields, for example `5 * * * *`"),
        ("", "must be a cron expression of five fields, for example `5 * * * *`"),
        ("0 6 31 2 *", "never fires: no date matches it"),
        ("0 6 * * 1 " + "x" * 300, "must be at most 256 characters"),
        ("1," * 150 + "1 6 * * *", "must be at most 256 characters"),
    ],
)
def test_other_schedules_are_refused(schedule, message):
    assert refused(schedule=schedule) == {"schedule": message}


def test_the_suites_own_limit_is_unchanged():
    """The shared check keeps five minutes for a suite (spec 027)."""
    assert suites.validate_schedule("*/5 * * * *") == "*/5 * * * *"
    with pytest.raises(suites.SuiteError, match="every 5 minutes"):
        suites.validate_schedule("* * * * *")


def test_recipients_are_none_to_ten_addresses():
    ten = [f"a{i}@example.org" for i in range(10)]
    assert reports.validate(data(recipients=ten)).recipients == ten
    assert refused(recipients=[*ten, "b@example.org"]) == {"recipients": "give at most 10 email addresses"}
    for bad in (
        "a@example.org, b@example.org",
        "no-at.example.org",
        "a b@example.org",
        "a@b",
        "a@example.org\x00",
    ):
        assert set(refused(recipients=[bad])) == {"recipients"}, bad
    assert set(refused(recipients=["a@example.org\r\nBcc: x@example.org"])) == {"recipients"}
    assert refused(recipients="a@example.org") == {"recipients": "must be a list of email addresses"}


def test_an_alert_rule_still_needs_one_recipient_and_refuses_control_characters():
    """Reports share the alert rules' check; a rule keeps its own lower limit (spec 031)."""
    problems: list[tuple[str, str]] = []
    assert alert_rules.clean_recipients([], lambda *p: problems.append(p)) == []
    assert problems == [("recipients", "give 1 to 10 email addresses")]
    problems.clear()
    alert_rules.clean_recipients(["ops@example.org\x00"], lambda *p: problems.append(p))
    assert [field for field, _ in problems] == ["recipients"]


def test_every_wrong_field_is_named_at_once():
    assert set(refused(name="", days=8, asset="a" * 201, schedule="x", recipients=["x"])) == {
        "name",
        "days",
        "asset",
        "schedule",
        "recipients",
    }


def test_the_window_is_full_days_that_end_yesterday():
    at = datetime(2026, 12, 14, 0, 10, tzinfo=UTC)
    assert reports.window_of(7, at) == (date(2026, 12, 7), date(2026, 12, 13))
    assert reports.window_of(30, at) == (date(2026, 11, 14), date(2026, 12, 13))
    assert reports.window_of(7, at - timedelta(minutes=11)) == (date(2026, 12, 6), date(2026, 12, 12))
    # The day is UTC's whatever the zone of `now`.
    riyadh = datetime.fromisoformat("2026-12-14T02:30:00+03:00")
    assert reports.window_of(7, riyadh)[1] == date(2026, 12, 12)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Plant A, weekly", "plant-a-weekly-2026-12-13"),
        ("  --Größe (kW)  ", "gr-e-kw-2026-12-13"),
        ("تقرير 😀", "report-2026-12-13"),
        ('a"b/c\\d.pdf', "a-b-c-d-pdf-2026-12-13"),
        ("x" * 120, "x" * 120 + "-2026-12-13"),
    ],
)
def test_file_name(name, expected):
    assert reports.file_name(name, date(2026, 12, 13)) == expected


def test_rows_are_ranked_lowest_overall_first_and_cut():
    def latest(n: int, overall: float) -> overview.Latest:
        return overview.Latest(uuid.UUID(int=n), {"overall": overall}, datetime(2026, 12, 13, tzinfo=UTC))

    ranked = reports.rank_rows([latest(3, 90.0), latest(2, 50.0), latest(1, 50.0), latest(4, 10.0)])
    assert [row.series_id.int for row in ranked] == [4, 1, 2, 3]
    many = [latest(i, float(i % 100)) for i in range(reports.MAX_ROWS + 7)]
    assert len(reports.rank_rows(many)) == reports.MAX_ROWS == 5000


def issue_of(fixed: dict) -> ReportIssue:
    return ReportIssue(
        id=uuid.UUID(int=7),
        report_id=uuid.UUID(int=5),
        window_start=date(2026, 12, 7),
        window_end=date(2026, 12, 13),
        content=fixed,
    )


def parsed(fixed: dict, recipients=("ops@example.org", "boss@example.org"), public_url=None):
    mail = reports.mail_of(issue_of(fixed), fixed, list(recipients), public_url)
    return message_from_bytes(report_message(mail, SENDER).as_bytes(), policy=policy.default)


def test_the_email_tells_the_numbers_and_carries_both_files():
    fixed = content()
    message = parsed(fixed, public_url="https://tabayyun.example.org/")
    assert message["To"] == "ops@example.org, boss@example.org" and message["From"] == SENDER
    assert message["Subject"] == "[Tabayyun] Plant A, weekly: 2026-12-07 to 2026-12-13"
    assert message["Auto-Submitted"] == "auto-generated"
    text = message.get_body(preferencelist=("plain",)).get_content()
    assert "Report: Plant A, weekly" in text and "Workspace: Plant A" in text
    assert "Overall score: mean 70.4, lowest 50.0, over 3 series scored." in text
    assert "Unresolved findings now: 1 critical, 2 high, 3 medium, 4 low." in text
    assert "New findings in the window: 37." in text
    link = f"https://tabayyun.example.org/reports/{uuid.UUID(int=5)}/issues/{uuid.UUID(int=7)}"
    assert f"Open: {link}" in text
    assert "You get this email because a report of this workspace names your address." in text
    pdf, sheet = message.iter_attachments()
    assert (
        pdf.get_filename() == "plant-a-weekly-2026-12-13.pdf" and pdf.get_content_type() == "application/pdf"
    )
    assert sheet.get_filename() == "plant-a-weekly-2026-12-13.csv" and sheet.get_content_type() == "text/csv"
    # The mailed files are what the downloads give.
    assert pdf.get_content() == report_pdf.render(fixed)
    assert sheet.get_payload(decode=True).decode() == report_csv.render(fixed)
    assert "plant-a-weekly-2026-12-13.pdf (the summary) and plant-a-weekly-2026-12-13.csv" in text


def test_the_email_lists_severities_most_severe_first_whatever_the_stored_order():
    """PostgreSQL's jsonb does not keep the order of an object's keys."""
    fixed = content()
    fixed["overview"]["findings"]["open"] = {"low": 4, "high": 2, "medium": 3, "critical": 1}
    text = parsed(fixed).get_body(preferencelist=("plain",)).get_content()
    assert "Unresolved findings now: 1 critical, 2 high, 3 medium, 4 low." in text


def test_the_email_of_an_empty_report_and_without_a_public_url():
    text = parsed(empty_content()).get_body(preferencelist=("plain",)).get_content()
    assert "No series was scored in this window." in text and "Open:" not in text
    assert "Unresolved findings now: 0 critical, 0 high, 0 medium, 0 low." in text


def test_a_csv_over_5_mb_is_left_out_and_the_text_says_so():
    fixed = content()
    long = "n" * 2000
    fixed["series"]["rows"] = [series_row(i, f"{long}-{i}", 50.0) for i in range(2700)]
    assert len(report_csv.render(fixed).encode()) > reports.MAX_CSV_ATTACHMENT_BYTES == 5 * 1024 * 1024
    message = parsed(fixed)
    [pdf] = message.iter_attachments()
    assert pdf.get_filename().endswith(".pdf")
    text = message.get_body(preferencelist=("plain",)).get_content()
    assert "too large for an email" in text and ".csv" not in text
    # Just under the limit it is attached.
    fixed["series"]["rows"] = fixed["series"]["rows"][:2400]
    assert len(report_csv.render(fixed).encode()) < reports.MAX_CSV_ATTACHMENT_BYTES
    assert len(list(parsed(fixed).iter_attachments())) == 2


def test_the_longest_and_oddest_name_makes_a_valid_subject_and_file_name():
    """What the API stores must be mailable: 120 characters, other scripts, and nothing in a
    name can start a second header."""
    for name in ("x" * 120, "تقرير الجودة 😀 " * 7, "Größe: ünïcödé " * 8):
        clean = reports.validate(data(name=name)).name
        message = parsed(content(name=clean))
        assert message["Subject"] == f"[Tabayyun] {clean}: 2026-12-07 to 2026-12-13"
        assert [a.get_filename()[-4:] for a in message.iter_attachments()] == [".pdf", ".csv"]
    # A name stored before the rule, with a line break: the subject stays one header.
    injected = parsed(content(name="weekly\r\nBcc: thief@example.org"))
    assert injected["Bcc"] is None and "thief@example.org" in injected["Subject"]
    assert "\n" not in injected["Subject"]


def test_the_report_tasks_are_registered():
    assert jobs_app.tasks[GENERATE_REPORT_TASK].queue == MAINTENANCE_QUEUE
    assert jobs_app.tasks[RUN_DUE_REPORTS_TASK].queue == MAINTENANCE_QUEUE
    assert jobs_app.tasks[SEND_REPORT_TASK].queue == MAIL_QUEUE
    periodic = {p.task.name: p.cron for p in jobs_app.periodic_registry.periodic_tasks.values()}
    assert periodic[RUN_DUE_REPORTS_TASK] == "* * * * *"
    retry = jobs_app.tasks[SEND_REPORT_TASK].retry_strategy
    assert retry.max_attempts == reports.MAIL_ATTEMPTS == 3
