"""Helpers of the tests that read the log output itself (spec 055): configure a format, read
what was written to stdout back as events, and put logging back as it was."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import structlog

from tabayyun import logs

STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
TOUCHED = (*logs.OWN_LOGGERS, *logs.LIBRARY_LOGGERS, *logs.UVICORN_LOGGERS)


@contextmanager
def configured(fmt: logs.Format, level: str = "info", **options: Any) -> Iterator[None]:
    """Logging as `logs.configure` sets it up, undone afterwards: no handler of ours left on
    the root logger, the levels as before, structlog at its defaults."""
    root = logging.getLogger()
    before = {name: logging.getLogger(name).level for name in TOUCHED}
    root_level = root.level
    logs.configure(service=options.pop("service", "api"), fmt=fmt, level=level, **options)
    try:
        yield
    finally:
        for handler in [h for h in root.handlers if isinstance(h, logs.StdoutHandler)]:
            root.removeHandler(handler)
        root.setLevel(root_level)
        for name, value in before.items():
            logging.getLogger(name).setLevel(value)
        logging.captureWarnings(False)
        structlog.reset_defaults()
        structlog.contextvars.clear_contextvars()


def json_lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """Everything written to stdout since the last read, each line parsed as one JSON object;
    fails when a line is not one. Nothing may have gone to stderr."""
    captured = capsys.readouterr()
    assert captured.err == "", captured.err
    events = []
    for line in captured.out.splitlines():
        event = json.loads(line)
        assert isinstance(event, dict), line
        events.append(event)
    return events
